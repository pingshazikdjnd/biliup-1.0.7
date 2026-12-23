use anyhow::{Context, Result};
use biliup::client::StatelessClient;
use biliup::error::Kind;
use biliup::uploader::bilibili::{Credit, ResponseData, Studio};
use biliup::uploader::credential::login_by_cookies;
use biliup::uploader::line::{self, Line, Probe};
use biliup::uploader::util::SubmitOption;
use biliup::uploader::VideoFile;
use futures::StreamExt;
use pyo3::prelude::*;
use pyo3::pyclass;

use std::collections::HashMap;
use std::path::PathBuf;
use std::str::FromStr;
use std::time::Instant;
use tracing::info;

use typed_builder::TypedBuilder;

#[pyclass(from_py_object)]
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum UploadLine {
    Bda2,
    Qn,
    Bldsa,
    Cnbldsa,
    Andsa,
    Atdsa,
    Cnbd,
    Anbd,
    Atbd,
    Tx,
    Cntx,
    Antx,
    Attx,
    Txa,
    Bda,
    Alia,
    Estx,
    Akbd,
}

impl UploadLine {
    fn line(self) -> Line {
        match self {
            Self::Bda2 => line::bda2(),
            Self::Qn => line::qn(),
            Self::Bldsa => line::bldsa(),
            Self::Cnbldsa => line::cnbldsa(),
            Self::Andsa => line::andsa(),
            Self::Atdsa => line::atdsa(),
            Self::Cnbd => line::cnbd(),
            Self::Anbd => line::anbd(),
            Self::Atbd => line::atbd(),
            Self::Tx => line::tx(),
            Self::Cntx => line::cntx(),
            Self::Antx => line::antx(),
            Self::Attx => line::attx(),
            Self::Txa => line::txa(),
            Self::Bda => line::bda(),
            Self::Alia => line::alia(),
            Self::Estx => line::estx(),
            Self::Akbd => line::akbd(),
        }
    }
}

#[derive(FromPyObject)]
pub struct PyCredit {
    #[pyo3(item("type"))]
    type_id: i8,
    #[pyo3(item("raw_text"))]
    raw_text: String,
    #[pyo3(item("biz_id"))]
    biz_id: Option<String>,
}

#[derive(TypedBuilder)]
pub struct StudioPre {
    video_path: Vec<PathBuf>,
    cookie_file: PathBuf,
    line: Option<UploadLine>,
    limit: usize,
    title: String,
    tid: u16,
    #[builder(default)]
    tid_v2: Option<u32>,
    tag: String,
    copyright: u8,
    source: String,
    desc: String,
    dynamic: String,
    cover: String,
    dtime: Option<u32>,
    dolby: u8,
    lossless_music: u8,
    no_reprint: u8,
    charging_pay: u8,
    #[builder(default = false)]
    up_close_reply: bool,
    #[builder(default = false)]
    up_selection_reply: bool,
    #[builder(default = false)]
    up_close_danmu: bool,
    desc_v2_credit: Vec<PyCredit>,
    #[builder(default)]
    extra_fields: Option<HashMap<String, serde_json::Value>>,
}

pub async fn upload(
    studio_pre: StudioPre,
    submit: Option<&str>,
    proxy: Option<&str>,
) -> Result<ResponseData> {
    let StudioPre {
        video_path,
        cookie_file,
        line,
        limit,
        title,
        tid,
        tid_v2,
        tag,
        copyright,
        source,
        desc,
        dynamic,
        cover,
        dtime,
        dolby,
        lossless_music,
        no_reprint,
        charging_pay,
        up_close_reply,
        up_selection_reply,
        up_close_danmu,
        desc_v2_credit,
        extra_fields,
    } = studio_pre;

    let bilibili = login_by_cookies(&cookie_file, proxy).await;
    let bilibili = match bilibili {
        Err(Kind::IO(_)) => bilibili.with_context(|| {
            String::from("open cookies file: ") + &cookie_file.to_string_lossy()
        })?,
        _ => bilibili?,
    };

    let client = StatelessClient::with_proxy(proxy);
    let mut videos = Vec::new();
    let line = match line {
        Some(line) => line.line(),
        None => Probe::probe(&client.client).await.unwrap_or_else(|error| {
            tracing::warn!("AUTO line probe failed: {error}; falling back to default");
            Line::default()
        }),
    };
    for video_path in video_path {
        println!("{:?}", video_path.canonicalize()?.to_str());
        info!("{line:?}");
        let video_file = VideoFile::new(&video_path)?;
        let total_size = video_file.total_size;
        let file_name = video_file.file_name.clone();
        let uploader = line.pre_upload(&bilibili, video_file).await?;

        let instant = Instant::now();

        let video = uploader
            .upload(client.clone(), limit, |vs| {
                vs.map(|vs| {
                    let chunk = vs?;
                    let len = chunk.len();
                    Ok((chunk, len))
                })
            })
            .await?;
        let t = instant.elapsed().as_millis();
        info!(
            "Upload completed: {file_name} => cost {:.2}s, {:.2} MB/s.",
            t as f64 / 1000.,
            total_size as f64 / 1000. / t as f64
        );
        videos.push(video);
    }

    let mut desc_v2 = Vec::new();
    for credit in desc_v2_credit {
        desc_v2.push(Credit {
            type_id: credit.type_id,
            raw_text: credit.raw_text,
            biz_id: credit.biz_id,
        });
    }

    let mut studio: Studio = Studio::builder()
        .desc(desc)
        .dtime(dtime)
        .copyright(copyright)
        .cover(cover)
        .dynamic(dynamic)
        .source(source)
        .tag(tag)
        .tid(tid)
        .tid_v2(tid_v2)
        .title(title)
        .videos(videos)
        .dolby(dolby)
        .lossless_music(lossless_music)
        .no_reprint(no_reprint)
        .charging_pay(charging_pay)
        .up_close_reply(up_close_reply)
        .up_selection_reply(up_selection_reply)
        .up_close_danmu(up_close_danmu)
        .desc_v2(Some(desc_v2))
        .extra_fields(extra_fields)
        .build();

    if !studio.cover.is_empty() {
        let url = bilibili
            .cover_up(
                &std::fs::read(&studio.cover)
                    .with_context(|| format!("cover: {}", studio.cover))?,
            )
            .await?;
        println!("{url}");
        studio.cover = url;
    }

    let submit = match submit.map(str::trim).filter(|s| !s.is_empty()) {
        Some(raw) => match SubmitOption::from_str(raw) {
            Ok(opt) => opt,
            Err(_) => {
                tracing::warn!(
                    "stream-gears uploader does not support submit_api={raw:?}; falling back to web"
                );
                SubmitOption::Web
            }
        },
        None => SubmitOption::Web,
    };

    let submit_result = match submit {
        SubmitOption::App => bilibili.submit_by_app(&studio, proxy).await?,
        SubmitOption::BCutAndroid => bilibili.submit_by_bcut_android(&studio, proxy).await?,
        SubmitOption::Web => bilibili.submit_by_web(&studio, proxy).await?,
    };
    Ok(submit_result)
}
