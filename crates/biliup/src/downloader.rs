use crate::downloader::httpflv::Connection;
use flv_parser::header;
use nom::Err;
use reqwest::header::{CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue};
use std::collections::HashMap;
use tracing::{debug, error, info};

use crate::downloader::util::{LifecycleFile, Segmentable};

use crate::client::StatelessClient;
use crate::downloader::extractor::CallbackFn;
use std::str::FromStr;

pub mod error;
pub mod extractor;
pub mod flv_parser;
pub mod flv_writer;
mod hls;
pub mod httpflv;
pub mod util;

fn is_hls_url(url: &str) -> bool {
    if let Ok(parsed) = reqwest::Url::parse(url) {
        return parsed.path().to_ascii_lowercase().ends_with(".m3u8");
    }
    let without_query = url.split(['?', '#']).next().unwrap_or(url);
    without_query.to_ascii_lowercase().ends_with(".m3u8")
}

fn is_hls_content_type(headers: &HeaderMap) -> bool {
    let Some(raw) = headers.get(CONTENT_TYPE).and_then(|v| v.to_str().ok()) else {
        return false;
    };
    let essence = raw
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    matches!(
        essence.as_str(),
        "application/vnd.apple.mpegurl"
            | "application/x-mpegurl"
            | "audio/mpegurl"
            | "audio/x-mpegurl"
            | "vnd.apple.mpegurl"
    ) || essence.ends_with("/mpegurl")
        || essence.ends_with(".mpegurl")
}

fn looks_like_hls_playlist(bytes: &[u8]) -> bool {
    let without_bom = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
    without_bom.trim_ascii_start().starts_with(b"#EXTM3U")
}

const MAX_INITIAL_HLS_PLAYLIST_BYTES: usize = 16 * 1024 * 1024;

pub async fn download_stream(
    url: &str,
    headers: HeaderMap,
    file_name: &str,
    segment: Segmentable,
    file_name_hook: Option<CallbackFn>,
    proxy: Option<&str>,
) -> anyhow::Result<()> {
    let client = StatelessClient::new(headers, proxy);
    if is_hls_url(url) {
        let file = LifecycleFile::new(file_name, "ts", file_name_hook);
        hls::download(url, &client, file, segment).await?;
        return Ok(());
    }

    let response = client.retryable(url).await?;
    let resolved_url = response.url().to_string();
    if is_hls_content_type(response.headers()) {
        let initial_bytes = Connection::new(response)
            .read_remaining_with_limit(&[], MAX_INITIAL_HLS_PLAYLIST_BYTES)
            .await?;
        let file = LifecycleFile::new(file_name, "ts", file_name_hook);
        hls::download_with_initial_playlist(
            &resolved_url,
            &client,
            file,
            segment,
            Some(initial_bytes),
        )
        .await?;
        return Ok(());
    }

    let mut connection = Connection::new(response);
    let bytes = connection.read_frame(9).await?;
    if looks_like_hls_playlist(&bytes) {
        debug!("Detected #EXTM3U playlist prefix from {resolved_url}; switching to HLS downloader");
        let initial_bytes = connection
            .read_remaining_with_limit(&bytes, MAX_INITIAL_HLS_PLAYLIST_BYTES)
            .await?;
        let file = LifecycleFile::new(file_name, "ts", file_name_hook);
        hls::download_with_initial_playlist(
            &resolved_url,
            &client,
            file,
            segment,
            Some(initial_bytes),
        )
        .await?;
        return Ok(());
    }

    match header(&bytes) {
        Ok((_i, header)) => {
            debug!("header: {header:#?}");
            info!("Downloading {}...", resolved_url);
            let file = LifecycleFile::new(file_name, "flv", file_name_hook);
            httpflv::download(connection, file, segment).await;
        }
        Err(Err::Incomplete(needed)) => {
            error!("needed: {needed:?}")
        }
        Err(e) => {
            debug!("non-FLV header from {resolved_url} ({e}); falling back to HLS downloader");
            let initial_bytes = connection
                .read_remaining_with_limit(&bytes, MAX_INITIAL_HLS_PLAYLIST_BYTES)
                .await?;
            let file = LifecycleFile::new(file_name, "ts", file_name_hook);
            hls::download_with_initial_playlist(
                &resolved_url,
                &client,
                file,
                segment,
                Some(initial_bytes),
            )
            .await?;
        }
    }
    Ok(())
}

#[tokio::main]
pub async fn download(
    url: &str,
    headers: HeaderMap,
    file_name: &str,
    segment: Segmentable,
    file_name_hook: Option<CallbackFn>,
    proxy: Option<&str>,
) -> anyhow::Result<()> {
    download_stream(url, headers, file_name, segment, file_name_hook, proxy).await
}

pub fn construct_headers(hash_map: HashMap<String, String>) -> HeaderMap {
    let mut headers = HeaderMap::new();
    for (key, value) in hash_map.iter() {
        match (HeaderName::from_str(key), HeaderValue::from_str(value)) {
            (Ok(name), Ok(val)) => {
                headers.insert(name, val);
            }
            (Err(e), _) => {
                tracing::warn!("Skipping invalid header name {:?}: {}", key, e);
            }
            (_, Err(e)) => {
                tracing::warn!("Skipping invalid header value for {:?}: {}", key, e);
            }
        }
    }
    headers
}

#[cfg(test)]
mod tests {
    use super::{
        download, download_stream, is_hls_content_type, is_hls_url, looks_like_hls_playlist,
    };
    use crate::downloader::util::Segmentable;
    use anyhow::Result;
    use reqwest::header::{CONTENT_TYPE, HeaderMap, HeaderValue, REFERER};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    use std::time::{SystemTime, UNIX_EPOCH};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[test]
    fn test_construct_headers_skips_invalid_values_without_panic() {
        let mut map = std::collections::HashMap::new();
        map.insert("Referer".to_string(), "https://live.bilibili.com/1".to_string());
        map.insert("Cookie".to_string(), "SESSDATA=abc\r\ninjected".to_string());
        map.insert("Bad Header Name".to_string(), "value".to_string());

        let headers = super::construct_headers(map);
        assert_eq!(headers.len(), 1);
        assert_eq!(
            headers.get("referer").unwrap(),
            "https://live.bilibili.com/1"
        );
    }

    #[test]
    fn hls_url_content_type_and_prefix_detection_cover_all_variants() {
        assert!(is_hls_url(
            "https://cdn.example.com/live/index.m3u8?token=abc"
        ));
        assert!(is_hls_url("http://127.0.0.1:8080/STREAM.M3U8#live"));
        assert!(!is_hls_url(
            "https://cdn.example.com/live/stream.flv?ext=.m3u8"
        ));

        for ct in [
            "application/vnd.apple.mpegurl",
            "application/vnd.apple.mpegurl; charset=utf-8",
            "application/x-mpegurl",
            "audio/mpegurl",
            "audio/x-mpegurl",
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(CONTENT_TYPE, HeaderValue::from_static(ct));
            assert!(is_hls_content_type(&headers), "{ct}");
        }
        let mut flv_headers = HeaderMap::new();
        flv_headers.insert(CONTENT_TYPE, HeaderValue::from_static("video/x-flv"));
        assert!(!is_hls_content_type(&flv_headers));

        assert!(looks_like_hls_playlist(b"#EXTM3U\n#EXT-X-VERSION:3\n"));
        assert!(looks_like_hls_playlist(b"\xEF\xBB\xBF  #EXTM3U\r\n"));
        assert!(!looks_like_hls_playlist(b"FLV\x01\x05\x00\x00\x00\x09"));
    }

    #[tokio::test]
    async fn m3u8_download_skips_flv_probe_and_requests_playlist_once() {
        let playlist_hits = Arc::new(AtomicUsize::new(0));
        let playlist_hits_srv = playlist_hits.clone();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let hits = playlist_hits_srv.clone();
                tokio::spawn(async move {
                    let mut buf = [0u8; 2048];
                    let n = sock.read(&mut buf).await.unwrap_or(0);
                    let req = String::from_utf8_lossy(&buf[..n]);
                    if req.starts_with("GET /live/index.m3u8") {
                        hits.fetch_add(1, Ordering::SeqCst);
                        let body = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1.0,\nseg0.ts\n#EXT-X-ENDLIST\n";
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                            body.len()
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                    } else if req.starts_with("GET /live/seg0.ts") {
                        let body = [0x47u8; 188];
                        let header = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = sock.write_all(header.as_bytes()).await;
                        let _ = sock.write_all(&body).await;
                    }
                });
            }
        });

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let temp = std::env::temp_dir().join(format!(
            "biliup_m3u8_once_{}_{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&temp).unwrap();
        let out_prefix = temp.join("recorded");

        let url = format!("http://127.0.0.1:{port}/live/index.m3u8?token=one-time");
        download_stream(
            &url,
            HeaderMap::new(),
            out_prefix.to_str().unwrap(),
            Segmentable::default(),
            None,
            None,
        )
        .await
        .expect("HLS .m3u8 download should succeed");

        assert_eq!(
            playlist_hits.load(Ordering::SeqCst),
            1,
            ".m3u8 playlist must be requested only once without a preliminary 9-byte FLV probe"
        );
        assert!(temp.join("recorded.ts").is_file());

        server.abort();
        let _ = std::fs::remove_dir_all(&temp);
    }

    #[tokio::test]
    async fn non_m3u8_hls_reuses_initial_response_without_refetch() {
        let ct_hits = Arc::new(AtomicUsize::new(0));
        let body_hits = Arc::new(AtomicUsize::new(0));
        let ct_hits_srv = ct_hits.clone();
        let body_hits_srv = body_hits.clone();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let ct_hits = ct_hits_srv.clone();
                let body_hits = body_hits_srv.clone();
                tokio::spawn(async move {
                    let mut buf = [0u8; 2048];
                    let n = sock.read(&mut buf).await.unwrap_or(0);
                    let req = String::from_utf8_lossy(&buf[..n]);
                    let playlist = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1.0,\nseg0.ts\n#EXT-X-ENDLIST\n";
                    if req.starts_with("GET /live/playlist-ct") {
                        ct_hits.fetch_add(1, Ordering::SeqCst);
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{playlist}",
                            playlist.len()
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                    } else if req.starts_with("GET /live/playlist-body") {
                        body_hits.fetch_add(1, Ordering::SeqCst);
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{playlist}",
                            playlist.len()
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                    } else if req.starts_with("GET /live/seg0.ts") {
                        let body = [0x47u8; 188];
                        let header = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = sock.write_all(header.as_bytes()).await;
                        let _ = sock.write_all(&body).await;
                    }
                });
            }
        });

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let temp = std::env::temp_dir().join(format!(
            "biliup_hls_reuse_{}_{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&temp).unwrap();

        download_stream(
            &format!("http://127.0.0.1:{port}/live/playlist-ct?token=one-shot"),
            HeaderMap::new(),
            temp.join("ct").to_str().unwrap(),
            Segmentable::default(),
            None,
            None,
        )
        .await
        .expect("Content-Type HLS download should reuse initial response");
        assert_eq!(ct_hits.load(Ordering::SeqCst), 1);
        assert!(temp.join("ct.ts").is_file());

        download_stream(
            &format!("http://127.0.0.1:{port}/live/playlist-body?token=one-shot"),
            HeaderMap::new(),
            temp.join("body").to_str().unwrap(),
            Segmentable::default(),
            None,
            None,
        )
        .await
        .expect("#EXTM3U prefix HLS download should reuse initial response");
        assert_eq!(body_hits.load(Ordering::SeqCst), 1);
        assert!(temp.join("body.ts").is_file());

        server.abort();
        let _ = std::fs::remove_dir_all(&temp);
    }

    #[test]
    #[ignore]
    fn it_works() -> Result<()> {
        tracing_subscriber::fmt::init();

        let mut headers = HeaderMap::new();
        headers.insert(
            REFERER,
            HeaderValue::from_static("https://live.bilibili.com"),
        );
        download(
            "",
            headers,
            "testdouyu%Y-%m-%dT%H_%M_%S",
            Segmentable::new(Some(std::time::Duration::from_secs(6000)), None),
            None,
            None,
        )?;
        Ok(())
    }
}
