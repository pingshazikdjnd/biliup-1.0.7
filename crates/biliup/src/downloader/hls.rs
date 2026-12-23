use crate::downloader::error::Result;
use crate::downloader::util::{LifecycleFile, Segmentable};
use bytes::Bytes;
use m3u8_rs::Playlist;

use std::fs::File;
use std::io::{BufWriter, Write};
use std::time::{Duration, Instant};
use tracing::{debug, error, info, warn};
use url::Url;

use crate::client::StatelessClient;

pub async fn download(
    url: &str,
    client: &StatelessClient,
    file: LifecycleFile,
    splitting: Segmentable,
) -> Result<()> {
    download_with_initial_playlist(url, client, file, splitting, None).await
}

pub async fn download_with_initial_playlist(
    url: &str,
    client: &StatelessClient,
    file: LifecycleFile,
    mut splitting: Segmentable,
    initial_playlist: Option<Bytes>,
) -> Result<()> {
    info!("Downloading {}...", url);
    let bytes = match initial_playlist {
        Some(bytes) => bytes,
        None => {
            let resp = client.retryable(url).await?;
            info!("{}", resp.status());
            resp.bytes().await?
        }
    };
    let mut ts_file = TsFile::new(file)?;

    let mut media_url = Url::parse(url)?;
    let mut pl = match m3u8_rs::parse_playlist(&bytes) {
        Ok((_i, Playlist::MasterPlaylist(pl))) => {
            info!("Master playlist:\n{:#?}", pl);
            let variant = pl.variants.first().ok_or_else(|| {
                crate::downloader::error::Error::Custom("Empty HLS master playlist".to_string())
            })?;
            media_url = media_url.join(&variant.uri)?;
            info!("media url: {media_url}");
            let resp = client.retryable(media_url.as_str()).await?;
            let bs = resp.bytes().await?;
            match m3u8_rs::parse_media_playlist(&bs) {
                Ok((_, pl)) => pl,
                Err(e) => {
                    return Err(crate::downloader::error::Error::Custom(format!(
                        "Unable to parse HLS media playlist: {e}"
                    )));
                }
            }
        }
        Ok((_i, Playlist::MediaPlaylist(pl))) => {
            info!("Media playlist:\n{:#?}", pl);
            info!("index {}", pl.media_sequence);
            pl
        }
        Err(e) => {
            return Err(crate::downloader::error::Error::Custom(format!(
                "HLS playlist parsing error: {e}"
            )));
        }
    };
    let mut previous_last_segment: Option<u64> = None;
    let mut last_progress = Instant::now();
    let mut parse_errors: u32 = 0;
    loop {
        if pl.segments.is_empty() {
            info!("Segments array is empty - stream finished");
            break;
        }
        let mut seq = pl.media_sequence;
        let mut downloaded_any = false;
        let total_segments = pl.segments.len();
        for (idx, segment) in pl.segments.iter().enumerate() {
            if previous_last_segment.is_none_or(|prev| seq > prev) {
                if let Some(prev) = previous_last_segment
                    && seq > prev.saturating_add(1)
                {
                    warn!("SEGMENT INFO SKIPPED");
                }
                debug!("Yield segment");
                if segment.discontinuity {
                    warn!("#EXT-X-DISCONTINUITY");
                    ts_file.create_new()?;
                    splitting.reset();
                }
                let length = download_to_file(
                    media_url.join(&segment.uri)?,
                    client,
                    ts_file.writer_mut()?,
                )
                .await?;
                splitting.increase_size(length);
                splitting.increase_time(Duration::from_secs(segment.duration.max(0.0) as u64));
                let is_final_endlist_segment = pl.end_list && idx + 1 == total_segments;
                if splitting.needed() && !is_final_endlist_segment {
                    ts_file.create_new()?;
                    splitting.reset();
                }
                previous_last_segment = Some(seq);
                downloaded_any = true;
            }
            seq += 1;
        }
        if pl.end_list {
            info!("HLS playlist reached EXT-X-ENDLIST - stream finished");
            break;
        }
        let poll_interval = Duration::from_secs((pl.target_duration / 2).clamp(1, 5));
        let stall_deadline = hls_stall_deadline(pl.target_duration);
        if downloaded_any {
            last_progress = Instant::now();
        } else {
            if last_progress.elapsed() >= stall_deadline {
                warn!(
                    "HLS playlist stalled without new segments for {:?} (target_duration={}s), stopping",
                    last_progress.elapsed(),
                    pl.target_duration
                );
                break;
            }
            tokio::time::sleep(poll_interval).await;
        }
        let resp = client.retryable(media_url.as_str()).await?;
        let bs = resp.bytes().await?;
        match m3u8_rs::parse_media_playlist(&bs) {
            Ok((_, playlist)) => {
                parse_errors = 0;
                pl = playlist;
            }
            Err(e) => {
                parse_errors += 1;
                warn!("Failed to parse refreshed HLS playlist ({parse_errors}/5): {e}");
                if parse_errors >= 5 {
                    return Err(crate::downloader::error::Error::Custom(format!(
                        "Repeated HLS playlist parse errors: {e}"
                    )));
                }
                tokio::time::sleep(poll_interval).await;
            }
        }
    }
    info!("Done...");
    Ok(())
}

fn hls_stall_deadline(target_duration_secs: u64) -> Duration {
    Duration::from_secs(target_duration_secs.saturating_mul(3).clamp(120, 600))
}

async fn download_to_file(url: Url, client: &StatelessClient, out: &mut impl Write) -> Result<u64> {
    debug!("url: {url}");
    let mut response = client.retryable(url.as_str()).await?;
    let mut length: u64 = 0;
    while let Some(chunk) = response.chunk().await? {
        length += chunk.len() as u64;
        out.write_all(&chunk)?;
    }
    // let mut out = File::options()
    //     .append(true)
    //     .open(format!("{file_name}.ts"))?;
    // let length = response.copy_to(out)?;
    Ok(length)
}

pub struct TsFile {
    pub buf_writer: Option<BufWriter<File>>,
    pub file: LifecycleFile,
}

impl TsFile {
    pub fn new(mut file: LifecycleFile) -> std::io::Result<Self> {
        let path = file.create()?;
        Ok(Self {
            buf_writer: Some(Self::create(path)?),
            file,
        })
    }

    fn flush_and_close(&mut self) -> std::io::Result<bool> {
        if let Some(mut writer) = self.buf_writer.take() {
            let flush_res = writer.flush();
            drop(writer);
            flush_res.map(|()| true)
        } else {
            Ok(false)
        }
    }

    pub fn writer_mut(&mut self) -> std::io::Result<&mut BufWriter<File>> {
        self.buf_writer.as_mut().ok_or_else(|| {
            std::io::Error::new(std::io::ErrorKind::BrokenPipe, "TsFile writer is closed")
        })
    }

    pub fn create_new(&mut self) -> std::io::Result<()> {
        if self.flush_and_close()? {
            self.file.rename();
        }
        let path = self.file.create()?;
        self.buf_writer = Some(Self::create(path)?);
        Ok(())
    }

    fn create<P: AsRef<std::path::Path>>(path: P) -> std::io::Result<BufWriter<File>> {
        let path = path.as_ref();
        let out = match File::create(path) {
            Ok(o) => o,
            Err(e) => {
                return Err(std::io::Error::new(
                    e.kind(),
                    format!("Unable to create file {}", path.display()),
                ));
            }
        };
        info!("create file {}", path.display());
        Ok(BufWriter::new(out))
    }
}

impl Drop for TsFile {
    fn drop(&mut self) {
        match self.flush_and_close() {
            Ok(true) => self.file.rename(),
            Ok(false) => {}
            Err(err) => {
                error!("Failed to flush TS file before finalizing: {err}");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::Result;
    use reqwest::Url;

    #[test]
    fn test_hls_stall_deadline_scales_with_target_duration() {
        assert_eq!(hls_stall_deadline(2), Duration::from_secs(120));
        assert_eq!(hls_stall_deadline(60), Duration::from_secs(180));
        assert_eq!(hls_stall_deadline(180), Duration::from_secs(540));
        assert_eq!(hls_stall_deadline(600), Duration::from_secs(600));
    }

    #[test]
    fn test_url() -> Result<()> {
        let url = Url::parse("h://host.path/to/remote/resource.m3u8")?;
        let scheme = url.scheme();
        let new_url = url.join("http://path.host/remote/resource.ts")?;
        println!("{url}, {scheme}");
        println!("{new_url}, {scheme}");
        Ok(())
    }

    #[test]
    fn it_works() -> Result<()> {
        // download(
        //     "test.ts")?;
        Ok(())
    }
}
