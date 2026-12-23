use crate::uploader::bilibili::Studio;
use crate::uploader::util::SubmitOption;
use crate::{Stream, error};
use bytes::Bytes;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::io;
use std::io::{ErrorKind, Read};
use std::ops::DerefMut;
use std::path::Path;
use std::pin::Pin;
use std::task::{Context, Poll};

pub mod bilibili;
pub mod credential;
pub mod line;
pub mod util;

#[derive(Deserialize, Serialize, Debug, Clone, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Uploader {
    Upos,
    Kodo,
    Bos,
    Gcs,
    Cos,
    #[serde(other)]
    Unsupported,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct User {
    pub account: Account,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Account {
    pub username: String,
    pub password: String,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct Config {
    pub user: Option<User>,
    pub line: Option<String>,
    #[serde(default = "default_limit")]
    pub limit: usize,
    #[serde(default = "default_submit")]
    pub submit: SubmitOption,
    pub streamers: HashMap<String, Studio>,
}

fn default_limit() -> usize {
    3
}

fn default_submit() -> SubmitOption {
    SubmitOption::Web
}

pub fn load_config(config: &Path) -> error::Result<Config> {
    let file = std::fs::File::open(config)?;
    let config: Config = serde_yaml::from_reader(file)?;
    // println!("body = {:?}", client);
    Ok(config)
}

type ReadChunkOutput = (std::fs::File, io::Result<Option<Bytes>>);

pub struct VideoStream {
    pub capacity: usize,
    file: Option<std::fs::File>,
    pending: Option<tokio::task::JoinHandle<ReadChunkOutput>>,
}

impl VideoStream {
    pub fn with_capacity(file: std::fs::File, capacity: usize) -> Self {
        VideoStream {
            capacity,
            file: Some(file),
            pending: None,
        }
    }

    fn read_chunk(file: &mut std::fs::File, capacity: usize) -> io::Result<Option<Bytes>> {
        if capacity == 0 {
            return Ok(None);
        }
        let mut buffer = bytes::BytesMut::zeroed(capacity);
        let mut len = 0;
        {
            let mut buf = buffer.deref_mut();
            while !buf.is_empty() {
                match file.read(buf) {
                    Ok(0) => break,
                    Ok(n) => {
                        let tmp = buf;
                        len += n;
                        buf = &mut tmp[n..];
                    }
                    Err(ref e) if e.kind() == ErrorKind::Interrupted => {}
                    Err(e) => return Err(e),
                }
            }
        }
        if len == 0 {
            Ok(None)
        } else {
            buffer.truncate(len);
            Ok(Some(buffer.freeze()))
        }
    }
}

impl Stream for VideoStream {
    type Item = io::Result<Bytes>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        loop {
            if let Some(handle) = this.pending.as_mut() {
                match std::future::Future::poll(Pin::new(handle), cx) {
                    Poll::Pending => return Poll::Pending,
                    Poll::Ready(Ok((file, Ok(Some(bytes))))) => {
                        this.pending = None;
                        this.file = Some(file);
                        return Poll::Ready(Some(Ok(bytes)));
                    }
                    Poll::Ready(Ok((_file, Ok(None)))) => {
                        this.pending = None;
                        return Poll::Ready(None);
                    }
                    Poll::Ready(Ok((_file, Err(err)))) => {
                        this.pending = None;
                        return Poll::Ready(Some(Err(err)));
                    }
                    Poll::Ready(Err(join_err)) => {
                        this.pending = None;
                        return Poll::Ready(Some(Err(io::Error::other(format!(
                            "video stream read task failed: {join_err}"
                        )))));
                    }
                }
            }

            let Some(mut file) = this.file.take() else {
                return Poll::Ready(None);
            };
            let capacity = this.capacity;
            if capacity == 0 {
                return Poll::Ready(None);
            }
            if let Ok(rt_handle) = tokio::runtime::Handle::try_current() {
                this.pending = Some(rt_handle.spawn_blocking(move || {
                    let res = Self::read_chunk(&mut file, capacity);
                    (file, res)
                }));
            } else {
                match Self::read_chunk(&mut file, capacity) {
                    Ok(Some(bytes)) => {
                        this.file = Some(file);
                        return Poll::Ready(Some(Ok(bytes)));
                    }
                    Ok(None) => return Poll::Ready(None),
                    Err(err) => return Poll::Ready(Some(Err(err))),
                }
            }
        }
    }
}

#[cfg(test)]
mod video_stream_tests {
    use super::{VideoFile, VideoStream};
    use futures::TryStreamExt;
    use std::io::Write;
    use std::path::PathBuf;
    use std::pin::Pin;
    use std::task::{Context, Poll, Waker};
    use std::time::{SystemTime, UNIX_EPOCH};

    fn unique_temp_dir(prefix: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "biliup_{prefix}_{}_{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[tokio::test]
    async fn video_stream_reads_exact_and_partial_chunks_without_corrupting_bytes() {
        let dir = unique_temp_dir("vs_exact");
        let path = dir.join("sample.bin");
        let expected: Vec<u8> = (0..25usize).map(|i| (i as u8).wrapping_mul(7)).collect();
        std::fs::write(&path, &expected).unwrap();

        let vf = VideoFile::new(&path).unwrap();
        assert_eq!(vf.total_size, 25);

        let chunks: Vec<bytes::Bytes> = vf.get_stream(8).unwrap().try_collect().await.unwrap();
        let sizes: Vec<usize> = chunks.iter().map(bytes::Bytes::len).collect();
        assert_eq!(sizes, vec![8, 8, 8, 1]);

        let mut combined = Vec::new();
        for chunk in chunks {
            combined.extend_from_slice(&chunk);
        }
        assert_eq!(combined, expected);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn video_stream_handles_empty_file_and_zero_capacity() {
        let dir = unique_temp_dir("vs_empty");
        let empty_path = dir.join("empty.bin");
        std::fs::File::create(&empty_path).unwrap();

        let empty_vf = VideoFile::new(&empty_path).unwrap();
        let chunks: Vec<bytes::Bytes> = empty_vf
            .get_stream(16)
            .unwrap()
            .try_collect()
            .await
            .unwrap();
        assert!(chunks.is_empty());

        let non_empty_path = dir.join("data.bin");
        let mut f = std::fs::File::create(&non_empty_path).unwrap();
        f.write_all(b"abcd").unwrap();
        f.sync_all().unwrap();
        let zero_cap_stream =
            VideoStream::with_capacity(std::fs::File::open(&non_empty_path).unwrap(), 0);
        let chunks: Vec<bytes::Bytes> = zero_cap_stream.try_collect().await.unwrap();
        assert!(chunks.is_empty());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn video_stream_offloads_reads_non_blockingly_on_current_thread_runtime() {
        let dir = unique_temp_dir("vs_nonblock");
        let path = dir.join("concurrent.bin");
        let payload = vec![0x5au8; 64 * 1024];
        std::fs::write(&path, &payload).unwrap();

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        rt.block_on(async {
            let mut stream = VideoStream::with_capacity(std::fs::File::open(&path).unwrap(), 16384);
            let mut cx = Context::from_waker(Waker::noop());
            let first_poll = futures::Stream::poll_next(Pin::new(&mut stream), &mut cx);
            let first_chunk_len = match first_poll {
                Poll::Pending => 0,
                Poll::Ready(Some(Ok(chunk))) => chunk.len(),
                other => panic!("unexpected poll state: {other:?}"),
            };

            let (chunks, companion_ticks) = tokio::join!(
                async move { stream.try_collect::<Vec<_>>().await.unwrap() },
                async {
                    let mut ticks = 0usize;
                    for _ in 0..4 {
                        tokio::task::yield_now().await;
                        ticks += 1;
                    }
                    ticks
                }
            );
            assert_eq!(companion_ticks, 4);
            let total: usize = first_chunk_len + chunks.iter().map(bytes::Bytes::len).sum::<usize>();
            assert_eq!(total, payload.len());
        });
        let _ = std::fs::remove_dir_all(&dir);
    }
}

pub struct VideoFile {
    pub total_size: u64,
    pub file_name: String,
    pub filepath: std::path::PathBuf,
    pub file: std::fs::File,
}

impl VideoFile {
    pub fn new(filepath: &std::path::Path) -> io::Result<Self> {
        let file = std::fs::File::open(filepath)?;
        let total_size = file.metadata()?.len();
        let file_name = filepath
            .file_name()
            .and_then(|file_name| file_name.to_str())
            .ok_or_else(|| io::Error::new(ErrorKind::NotFound, "the path terminates in .."))?;
        Ok(Self {
            file,
            // capacity: 10485760,
            total_size,
            file_name: file_name.into(),
            filepath: filepath.into(),
        })
    }

    pub fn get_stream(&self, capacity: usize) -> io::Result<VideoStream> {
        Ok(VideoStream::with_capacity(self.file.try_clone()?, capacity))
    }
}
