use crate::downloader::flv_parser::{
    AACPacketType, AVCPacketType, CodecId, FrameType, SoundFormat, TagData, TagHeader, TagType,
    aac_audio_packet_header, avc_video_packet_header, script_data, tag_data, tag_header,
};
use crate::downloader::flv_writer::{FlvFile, FlvTag, TagDataHeader};
use crate::downloader::util::{LifecycleFile, Segmentable};
use bytes::{BufMut, Bytes, BytesMut};
use nom::{Err, IResult};
use reqwest::Response;

use std::time::Duration;
use tokio::time::timeout;
use tracing::{info, warn};

pub async fn download(connection: Connection, file: LifecycleFile, segment: Segmentable) {
    let file_name = file.file_name.clone();
    match parse_flv(connection, file, segment).await {
        Ok(_) => {
            info!("Done... {}", file_name);
        }
        Err(e) => {
            warn!("{e}")
        }
    }
}

fn flush_tags_cache(
    out: &mut FlvFile,
    flv_tags_cache: &mut Vec<(TagHeader, Bytes, Bytes)>,
    segment: &mut Segmentable,
    prev_timestamp: &mut Option<u32>,
) -> std::io::Result<()> {
    for (tag_header, flv_tag_data, previous_tag_size_bytes) in flv_tags_cache.drain(..) {
        if let Some(prev) = *prev_timestamp
            && tag_header.timestamp < prev
        {
            warn!(
                "Non-monotonous DTS in output stream; previous: {}, current: {};",
                prev, tag_header.timestamp
            );
        }
        out.write_tag(&tag_header, &flv_tag_data, &previous_tag_size_bytes)?;
        segment.increase_size(11u64 + tag_header.data_size as u64 + 4u64);
        *prev_timestamp = Some(tag_header.timestamp);
    }
    Ok(())
}

pub(crate) async fn parse_flv(
    mut connection: Connection,
    file: LifecycleFile,
    mut segment: Segmentable,
) -> crate::downloader::error::Result<()> {
    let mut flv_tags_cache: Vec<(TagHeader, Bytes, Bytes)> = Vec::new();
    let _previous_tag_size = connection.read_frame(4).await?;

    let mut out = FlvFile::new(file)?;
    segment.set_size_position(9 + 4);
    let mut on_meta_data: Option<(TagHeader, Bytes, Bytes)> = None;
    let mut aac_sequence_header: Option<(TagHeader, Bytes, Bytes)> = None;
    let mut h264_sequence_header: Option<(TagHeader, Bytes, Bytes)> = None;
    let mut prev_timestamp: Option<u32> = None;
    let mut prev_keyframe_timestamp: Option<u64> = None;
    let mut has_written_nonzero_pts = false;
    let mut has_video_stream = false;
    let mut create_new = false;
    // 当前分段是否已收到非序列头的实际音视频媒体帧（避免视频与音频序列头紧挨着变更时切出无媒体空段）
    let mut segment_has_media = false;
    // AAC 序列头变更等待下一个视频关键帧切段时暂不写进旧段尾部；若切段前先到了新采样率的原始音频帧则补写
    let mut pending_new_aac_header = false;

    let loop_result: crate::downloader::error::Result<()> = async {
        loop {
            let tag_header_bytes = connection.read_frame(11).await?;
            if tag_header_bytes.len() < 11 {
                break;
            }

            let (_, tag_header) = map_parse_err(tag_header(&tag_header_bytes), "tag header")?;
            let data_size = tag_header.data_size as usize;

            let bytes = connection.read_frame(data_size).await?;
            if bytes.len() < data_size {
                break;
            }
            let previous_tag_size = connection.read_frame(4).await?;
            if previous_tag_size.len() < 4 {
                break;
            }

            let (i, flv_tag_data) = map_parse_err(
                tag_data(tag_header.tag_type, data_size)(&bytes),
                "tag data",
            )?;
            let mut is_aac_sequence_header = false;
            let mut aac_sequence_changed = false;
            let mut is_video_sequence_header = false;
            let mut video_sequence_changed = false;

            let flv_tag = match flv_tag_data {
                TagData::Audio(audio_data) => {
                    let packet_type = if audio_data.sound_format == SoundFormat::AAC {
                        let (_, packet_header) = map_parse_err(
                            aac_audio_packet_header(audio_data.sound_data),
                            "aac audio packet header",
                        )?;
                        if packet_header.packet_type == AACPacketType::SequenceHeader {
                            is_aac_sequence_header = true;
                            if let Some((_, binary_data, _)) = &aac_sequence_header {
                                warn!("Unexpected aac sequence header tag. {tag_header:?}");
                                if bytes != binary_data {
                                    aac_sequence_changed = true;
                                    warn!("Different aac sequence header tag. {tag_header:?}");
                                }
                            }
                            aac_sequence_header =
                                Some((tag_header, bytes.clone(), previous_tag_size.clone()));
                        }
                        Some(packet_header.packet_type)
                    } else {
                        None
                    };

                    FlvTag {
                        header: tag_header,
                        data: TagDataHeader::Audio {
                            sound_format: audio_data.sound_format,
                            sound_rate: audio_data.sound_rate,
                            sound_size: audio_data.sound_size,
                            sound_type: audio_data.sound_type,
                            packet_type,
                        },
                    }
                }
                TagData::Video(video_data) => {
                    has_video_stream = true;
                    let (packet_type, composition_time) = if CodecId::H264 == video_data.codec_id {
                        let (_, avc_video_header) = map_parse_err(
                            avc_video_packet_header(video_data.video_data),
                            "avc video packet header",
                        )?;
                        if avc_video_header.packet_type == AVCPacketType::SequenceHeader {
                            is_video_sequence_header = true;
                            if let Some((_, binary_data, _)) = &h264_sequence_header {
                                warn!("Unexpected h264 sequence header tag. {tag_header:?}");
                                if bytes != binary_data {
                                    video_sequence_changed = true;
                                    warn!("Different h264 sequence header tag. {tag_header:?}");
                                }
                            }
                            h264_sequence_header =
                                Some((tag_header, bytes.clone(), previous_tag_size.clone()));
                        }
                        (
                            Some(avc_video_header.packet_type),
                            Some(avc_video_header.composition_time),
                        )
                    } else {
                        (None, None)
                    };

                    FlvTag {
                        header: tag_header,
                        data: TagDataHeader::Video {
                            frame_type: video_data.frame_type,
                            codec_id: video_data.codec_id,
                            packet_type,
                            composition_time,
                        },
                    }
                }
                TagData::Script => {
                    let tag_data = match map_parse_err(script_data(i), "script tag") {
                        Ok((_, td)) => td,
                        Err(e) => {
                            warn!("Skipping malformed script tag: {e}");
                            flv_tags_cache.push((
                                tag_header,
                                bytes.clone(),
                                previous_tag_size.clone(),
                            ));
                            continue;
                        }
                    };
                    if on_meta_data.is_some() {
                        warn!("Unexpected script tag. {tag_header:?}");
                    }
                    on_meta_data = Some((tag_header, bytes.clone(), previous_tag_size.clone()));

                    FlvTag {
                        header: tag_header,
                        data: TagDataHeader::Script(tag_data),
                    }
                }
            };

            if video_sequence_changed {
                if segment_has_media {
                    create_new = true;
                } else {
                    // 当前分段尚未写入媒体帧（如刚因 AAC 序列头切段）：原地替换缓存中的视频序列头，不重复切段
                    if let Some(slot) = flv_tags_cache
                        .iter_mut()
                        .find(|(h, _, _)| h.tag_type == TagType::Video)
                    {
                        *slot = (tag_header, bytes.clone(), previous_tag_size.clone());
                    } else {
                        flv_tags_cache.push((tag_header, bytes.clone(), previous_tag_size.clone()));
                    }
                    continue;
                }
            }

            if aac_sequence_changed {
                if !segment_has_media {
                    // 刚因视频序列头变化切出新分段且尚未收到媒体帧：直接替换新分段开头的 AAC 序列头
                    if let Some(slot) = flv_tags_cache
                        .iter_mut()
                        .find(|(h, _, _)| h.tag_type == TagType::Audio)
                    {
                        *slot = (tag_header, bytes.clone(), previous_tag_size.clone());
                    } else {
                        flv_tags_cache.push((tag_header, bytes.clone(), previous_tag_size.clone()));
                    }
                    continue;
                }
                if !has_video_stream {
                    // 纯音频 AAC 流没有视频关键帧，直接刷盘并切出新分段
                    let timestamp = tag_header.timestamp as u64;
                    if !has_written_nonzero_pts && timestamp != 0 {
                        segment.set_start_time(Duration::from_millis(timestamp));
                    }
                    segment.set_time_position(Duration::from_millis(timestamp));
                    flush_tags_cache(
                        &mut out,
                        &mut flv_tags_cache,
                        &mut segment,
                        &mut prev_timestamp,
                    )?;
                    segment.set_start_time(Duration::from_millis(timestamp));
                    has_written_nonzero_pts = timestamp != 0;
                    segment.set_size_position(9 + 4);
                    prev_timestamp = None;
                    prev_keyframe_timestamp = None;
                    if let Some(meta) = on_meta_data.as_ref() {
                        flv_tags_cache.push(meta.clone());
                    }
                    if let Some(aac) = aac_sequence_header.as_ref() {
                        flv_tags_cache.push(aac.clone());
                    }
                    info!("{} splitting.{segment:?}", out.file.file_name);
                    out.create_new()?;
                    create_new = false;
                    pending_new_aac_header = false;
                    segment_has_media = false;
                    continue;
                }
                // 音视频流等待下一个视频关键帧对齐切段，避免新段以非关键帧起步
                create_new = true;
                pending_new_aac_header = true;
                continue;
            }

            match &flv_tag {
                FlvTag {
                    data:
                        TagDataHeader::Video {
                            frame_type: FrameType::Key,
                            ..
                        },
                    ..
                } => {
                    let timestamp = flv_tag.header.timestamp as u64;
                    if (!has_written_nonzero_pts && timestamp != 0)
                        || prev_keyframe_timestamp.is_some_and(|prev_kf| timestamp < prev_kf)
                    {
                        segment.set_start_time(Duration::from_millis(timestamp));
                    }
                    prev_keyframe_timestamp = Some(timestamp);
                    segment.set_time_position(Duration::from_millis(timestamp));
                    flush_tags_cache(
                        &mut out,
                        &mut flv_tags_cache,
                        &mut segment,
                        &mut prev_timestamp,
                    )?;
                    if prev_timestamp.unwrap_or(0) != 0 {
                        has_written_nonzero_pts = true;
                    }

                    let mut split_injected_video_header = false;
                    if segment.needed() || create_new {
                        segment.set_start_time(Duration::from_millis(timestamp));
                        has_written_nonzero_pts = timestamp != 0;
                        segment.set_size_position(9 + 4);
                        prev_timestamp = None;
                        pending_new_aac_header = false;

                        if let Some((meta_header, meta_bytes, previous_meta_tag_size)) =
                            on_meta_data.as_ref()
                        {
                            flv_tags_cache.push((
                                *meta_header,
                                meta_bytes.clone(),
                                previous_meta_tag_size.clone(),
                            ));
                        }
                        if let Some(aac_header) = aac_sequence_header.as_ref() {
                            flv_tags_cache.push(aac_header.clone());
                        }
                        if let Some(h264_header) = h264_sequence_header.as_ref() {
                            flv_tags_cache.push(h264_header.clone());
                            split_injected_video_header = true;
                        }
                        info!("{} splitting.{segment:?}", out.file.file_name);
                        out.create_new()?;
                        create_new = false;
                        segment_has_media = false;
                    }
                    // 本帧本身是触发或赶上切段的视频序列头时，上面已向新分段注入过同一份序列头，跳过二次压入
                    if !(is_video_sequence_header && split_injected_video_header) {
                        flv_tags_cache.push((tag_header, bytes.clone(), previous_tag_size.clone()));
                    }
                    if !is_video_sequence_header {
                        segment_has_media = true;
                    }
                }
                _ => {
                    if pending_new_aac_header
                        && tag_header.tag_type == TagType::Audio
                        && !is_aac_sequence_header
                    {
                        if let Some(aac_header) = aac_sequence_header.as_ref() {
                            flv_tags_cache.push(aac_header.clone());
                        }
                        pending_new_aac_header = false;
                    }
                    flv_tags_cache.push((tag_header, bytes.clone(), previous_tag_size.clone()));
                    if matches!(tag_header.tag_type, TagType::Audio | TagType::Video)
                        && !is_aac_sequence_header
                        && !is_video_sequence_header
                    {
                        segment_has_media = true;
                    }
                }
            }
        }
        Ok(())
    }
    .await;

    // 无论正常 EOF 还是中途断流，都将最后一个 GOP 缓存刷入当前分段避免丢尾帧
    if let Err(flush_err) = flush_tags_cache(
        &mut out,
        &mut flv_tags_cache,
        &mut segment,
        &mut prev_timestamp,
    ) {
        if loop_result.is_ok() {
            return Err(flush_err.into());
        }
        warn!("Failed to flush trailing FLV tags cache after read error: {flush_err}");
    }

    loop_result
}

pub fn map_parse_err<'a, T>(
    i_result: IResult<&'a [u8], T>,
    msg: &str,
) -> core::result::Result<(&'a [u8], T), crate::downloader::error::Error> {
    match i_result {
        Ok((i, res)) => Ok((i, res)),
        Err(nom::Err::Incomplete(needed)) => Err(crate::downloader::error::Error::NomIncomplete(
            msg.to_string(),
            needed,
        )),
        Err(Err::Error(e)) => Err(crate::downloader::error::Error::Custom(format!(
            "parse {msg} err: {:?}",
            e.code
        ))),
        Err(Err::Failure(f)) => Err(crate::downloader::error::Error::Custom(format!(
            "{msg} failure: {:?}",
            f.code
        ))),
    }
}

pub struct Connection {
    resp: Response,
    buffer: BytesMut,
}

impl Connection {
    pub fn new(resp: Response) -> Connection {
        Connection {
            resp,
            buffer: BytesMut::with_capacity(8 * 1024),
        }
    }

    pub async fn read_frame(
        &mut self,
        chunk_size: usize,
    ) -> crate::downloader::error::Result<Bytes> {
        loop {
            if chunk_size <= self.buffer.len() {
                return Ok(self.buffer.split_to(chunk_size).freeze());
            }
            match timeout(Duration::from_secs(30), self.resp.chunk()).await? {
                Ok(Some(chunk)) => {
                    self.buffer.put(chunk);
                }
                _ => {
                    return Ok(self.buffer.split().freeze());
                }
            }
        }
    }

    pub async fn read_remaining_with_limit(
        mut self,
        prefix: &[u8],
        max_bytes: usize,
    ) -> crate::downloader::error::Result<Bytes> {
        if prefix.len() > max_bytes || self.buffer.len() > max_bytes - prefix.len() {
            return Err(crate::downloader::error::Error::Custom(format!(
                "Initial response body exceeds {max_bytes} bytes limit"
            )));
        }
        let mut out = BytesMut::with_capacity(prefix.len() + self.buffer.len());
        out.extend_from_slice(prefix);
        out.extend_from_slice(&self.buffer);
        while let Some(chunk) = timeout(Duration::from_secs(30), self.resp.chunk()).await?? {
            if out.len().saturating_add(chunk.len()) > max_bytes {
                return Err(crate::downloader::error::Error::Custom(format!(
                    "Initial response body exceeds {max_bytes} bytes limit"
                )));
            }
            out.extend_from_slice(&chunk);
        }
        Ok(out.freeze())
    }
}

#[cfg(test)]
mod tests {
    use super::{Connection, parse_flv};
    use crate::downloader::util::{LifecycleFile, Segmentable};
    use anyhow::Result;
    use bytes::{Buf, BufMut, BytesMut};
    use std::sync::{Arc, Mutex};
    use std::time::{SystemTime, UNIX_EPOCH};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    fn push_tag(out: &mut Vec<u8>, tag_type: u8, ts_ms: u32, data: &[u8]) {
        let size = data.len() as u32;
        out.push(tag_type);
        out.extend_from_slice(&size.to_be_bytes()[1..4]);
        out.extend_from_slice(&ts_ms.to_be_bytes()[1..4]);
        out.push((ts_ms >> 24) as u8);
        out.extend_from_slice(&[0, 0, 0]);
        out.extend_from_slice(data);
        out.extend_from_slice(&(11 + size).to_be_bytes());
    }

    #[test]
    fn byte_it_works() -> Result<()> {
        let mut bb = bytes::BytesMut::with_capacity(10);
        bb.put(&b"hello"[..]);
        bb.advance(5);
        bb.put(&b"hello"[..]);
        bb.put(&b"hello"[..]);

        let mut buf = BytesMut::with_capacity(11);
        buf.put(&b"hello world"[..]);

        let other = buf.split();

        assert!(buf.is_empty());
        assert_eq!(0, buf.capacity());
        assert_eq!(11, other.capacity());
        assert_eq!(other, b"hello world"[..]);

        Ok(())
    }

    #[test]
    fn test_map_parse_err_returns_err_instead_of_panicking() {
        let err: nom::IResult<&[u8], ()> = Err(nom::Err::Error(nom::error::Error::new(
            &b"bad"[..],
            nom::error::ErrorKind::Tag,
        )));
        let res = super::map_parse_err(err, "tag header");
        assert!(res.is_err());
    }

    #[tokio::test]
    async fn changed_video_and_aac_sequence_headers_split_without_duplicates_or_empty_segments() {
        let aac_44k = [0xaf, 0x00, 0x12, 0x10];
        let aac_48k = [0xaf, 0x00, 0x11, 0x90];
        let avc_1 = [0x17, 0x00, 0x00, 0x00, 0x00, 0x01, 0x64, 0x00, 0x1f];
        let avc_2 = [0x17, 0x00, 0x00, 0x00, 0x00, 0x01, 0x64, 0x00, 0x28];
        let keyframe = [0x17, 0x01, 0, 0, 0, 0xaa];
        let audio_raw = [0xaf, 0x01, 0x21];

        let mut body = vec![0, 0, 0, 0]; // PreviousTagSize0
        push_tag(&mut body, 8, 0, &aac_44k);
        push_tag(&mut body, 9, 0, &avc_1);
        push_tag(&mut body, 9, 1000, &keyframe);
        push_tag(&mut body, 8, 1020, &audio_raw);

        // 视频与 AAC 序列头连续变化，应只切出 1 个新分段且新分段中各序列头仅出现 1 次
        push_tag(&mut body, 9, 2000, &avc_2);
        push_tag(&mut body, 8, 2000, &aac_48k);
        push_tag(&mut body, 9, 2040, &keyframe);
        push_tag(&mut body, 8, 2060, &audio_raw);

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let body_srv = body.clone();
        let server = tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let mut req = [0u8; 1024];
                let _ = sock.read(&mut req).await;
                let header = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: video/x-flv\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body_srv.len()
                );
                let _ = sock.write_all(header.as_bytes()).await;
                let _ = sock.write_all(&body_srv).await;
            }
        });

        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let resp = client.get(format!("http://{addr}/stream.flv")).send().await.unwrap();

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let temp = std::env::temp_dir().join(format!(
            "biliup_flv_dedup_{}_{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&temp).unwrap();
        let prefix = temp.join("seg");
        let created_files: Arc<Mutex<Vec<String>>> = Arc::default();
        let created_cb = created_files.clone();
        let file = LifecycleFile::new(
            prefix.to_str().unwrap(),
            "flv",
            Some(Box::new(move |name| {
                created_cb.lock().unwrap().push(name.to_string());
            })),
        );

        parse_flv(Connection::new(resp), file, Segmentable::default())
            .await
            .unwrap();

        let files = created_files.lock().unwrap().clone();
        assert_eq!(files.len(), 2, "expected 2 segments, got {files:?}");

        let second = std::fs::read(&files[1]).unwrap();
        let avc2_count = second.windows(avc_2.len()).filter(|w| *w == &avc_2[..]).count();
        let aac48_count = second.windows(aac_48k.len()).filter(|w| *w == &aac_48k[..]).count();
        let keyframe_count = second.windows(keyframe.len()).filter(|w| *w == &keyframe[..]).count();
        assert_eq!(avc2_count, 1, "new segment must contain avc_2 exactly once");
        assert_eq!(aac48_count, 1, "new segment must contain aac_48k exactly once");
        assert_eq!(keyframe_count, 1, "new segment must contain keyframe media");

        server.abort();
        let _ = std::fs::remove_dir_all(&temp);
    }

    #[test]
    fn flush_tags_cache_records_last_written_timestamp_after_rollback() {
        use super::{FlvFile, TagHeader, TagType, flush_tags_cache};
        use bytes::Bytes;

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let temp = std::env::temp_dir().join(format!(
            "biliup_flv_ts_{}_{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&temp).unwrap();
        let prefix = temp.join("ts");
        let file = LifecycleFile::new(prefix.to_str().unwrap(), "flv", None);
        let mut out = FlvFile::new(file).unwrap();
        let mut segment = Segmentable::default();
        let mut prev_timestamp = None;
        let mut cache = vec![
            (
                TagHeader {
                    tag_type: TagType::Audio,
                    data_size: 2,
                    timestamp: 1000,
                    stream_id: 0,
                },
                Bytes::from_static(&[0xaf, 0x01]),
                Bytes::from_static(&[0, 0, 0, 13]),
            ),
            (
                TagHeader {
                    tag_type: TagType::Audio,
                    data_size: 2,
                    timestamp: 200,
                    stream_id: 0,
                },
                Bytes::from_static(&[0xaf, 0x01]),
                Bytes::from_static(&[0, 0, 0, 13]),
            ),
            (
                TagHeader {
                    tag_type: TagType::Audio,
                    data_size: 2,
                    timestamp: 240,
                    stream_id: 0,
                },
                Bytes::from_static(&[0xaf, 0x01]),
                Bytes::from_static(&[0, 0, 0, 13]),
            ),
        ];

        flush_tags_cache(&mut out, &mut cache, &mut segment, &mut prev_timestamp).unwrap();
        assert_eq!(prev_timestamp, Some(240));
        drop(out);
        let _ = std::fs::remove_dir_all(&temp);
    }
}
