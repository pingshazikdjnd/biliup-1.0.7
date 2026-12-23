mod login;
mod uploader;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use time::macros::format_description;
use uploader::{PyCredit, StudioPre};

use std::collections::HashMap;
use std::panic::{self, AssertUnwindSafe};
use std::path::PathBuf;
use std::time::Duration;

use crate::uploader::UploadLine;
use biliup::credential::Credential;
use biliup::downloader::construct_headers;
use biliup::downloader::extractor::CallbackFn;
use biliup::downloader::util::Segmentable;
use biliup::uploader::bilibili::ResponseData;

use tracing_subscriber::layer::SubscriberExt;

fn panic_payload_message(payload: &(dyn std::any::Any + Send)) -> &str {
    payload
        .downcast_ref::<&str>()
        .copied()
        .or_else(|| payload.downcast_ref::<String>().map(String::as_str))
        .unwrap_or("unknown panic")
}

fn catch_panic_with_reason<T>(f: impl FnOnce() -> T) -> Result<T, String> {
    panic::catch_unwind(AssertUnwindSafe(f))
        .map_err(|payload| panic_payload_message(payload.as_ref()).to_string())
}

fn catch_ffi_panic<T>(context: &str, f: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    match catch_panic_with_reason(f) {
        Ok(result) => result,
        Err(reason) => Err(PyRuntimeError::new_err(format!("{context}: {reason}"))),
    }
}

#[derive(Debug, Clone)]
#[pyclass(from_py_object, set_all)]
pub struct PySegment {
    time: Option<u64>,
    size: Option<u64>,
}

#[pymethods]
impl PySegment {
    #[new]
    fn new() -> Self {
        PySegment {
            time: None,
            size: None,
        }
    }
}

#[pyfunction]
#[pyo3(signature = (url,header_map,file_name,segment,proxy = None))]
fn download(
    py: Python<'_>,
    url: &str,
    header_map: HashMap<String, String>,
    file_name: &str,
    segment: PySegment,
    proxy: Option<String>,
) -> PyResult<()> {
    download_with_callback(py, url, header_map, file_name, segment, None, proxy)
}

#[pyfunction]
#[pyo3(signature = (url,header_map,file_name,segment,file_name_callback_fn = None,proxy = None))]
fn download_with_callback(
    py: Python<'_>,
    url: &str,
    header_map: HashMap<String, String>,
    file_name: &str,
    segment: PySegment,
    file_name_callback_fn: Option<Py<PyAny>>,
    proxy: Option<String>,
) -> PyResult<()> {
    py.detach(|| {
        catch_ffi_panic(&format!("download from {url} failed"), || {
            let local_time = tracing_subscriber::fmt::time::LocalTime::new(format_description!(
                "[year]-[month]-[day] [hour]:[minute]:[second]"
            ));
            let formatting_layer = tracing_subscriber::FmtSubscriber::builder()
                .with_timer(local_time.clone())
                .finish();
            let file_appender = tracing_appender::rolling::never("", "download.log");
            let (non_blocking, _guard) = tracing_appender::non_blocking(file_appender);
            let file_layer = tracing_subscriber::fmt::layer()
                .with_ansi(false)
                .with_timer(local_time)
                .with_writer(non_blocking);

            let segmentable = match (segment.time, segment.size) {
                (Some(time), Some(size)) => {
                    Segmentable::new(Some(Duration::from_secs(time)), Some(size))
                }
                (Some(time), None) => Segmentable::new(Some(Duration::from_secs(time)), None),
                (None, Some(size)) => Segmentable::new(None, Some(size)),
                (None, None) => Segmentable::default(),
            };

            let file_name_hook = file_name_callback_fn.map(|callback_fn| -> CallbackFn {
                Box::new(move |fmt_file_name| {
                    Python::attach(|py| match callback_fn.call1(py, (fmt_file_name,)) {
                        Ok(_) => {}
                        Err(_) => {
                            tracing::error!("Unable to invoke the callback function.")
                        }
                    })
                })
            });

            let collector = formatting_layer.with(file_layer);
            tracing::subscriber::with_default(collector, || -> PyResult<()> {
                let map = construct_headers(header_map);
                match biliup::downloader::download(
                    url,
                    map,
                    file_name,
                    segmentable,
                    file_name_hook,
                    proxy.as_deref(),
                ) {
                    Ok(res) => Ok(res),
                    Err(err) => Err(PyRuntimeError::new_err(format!(
                        "{}, {}",
                        err.root_cause(),
                        err
                    ))),
                }
            })
        })
    })
}

#[pyfunction]
#[pyo3(signature = (file = "cookies.json".to_string(), proxy = None))]
fn login_by_cookies(py: Python<'_>, file: String, proxy: Option<String>) -> PyResult<bool> {
    py.detach(|| {
        catch_ffi_panic("login_by_cookies failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result =
                rt.block_on(async { login::login_by_cookies(&file, proxy.as_deref()).await });
            match result {
                Ok(_) => Ok(true),
                Err(err) => Err(PyRuntimeError::new_err(format!(
                    "{}, {}",
                    err.root_cause(),
                    err
                ))),
            }
        })
    })
}

#[pyfunction]
fn send_sms(
    py: Python<'_>,
    country_code: u32,
    phone: u64,
    proxy: Option<String>,
) -> PyResult<String> {
    py.detach(|| {
        catch_ffi_panic("send_sms failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result =
                rt.block_on(async { login::send_sms(country_code, phone, proxy.as_deref()).await });
            match result {
                Ok(res) => Ok(res.to_string()),
                Err(err) => Err(PyRuntimeError::new_err(format!("{err}"))),
            }
        })
    })
}

#[pyfunction]
fn login_by_sms(
    py: Python<'_>,
    code: u32,
    ret: String,
    proxy: Option<String>,
) -> PyResult<bool> {
    let payload: serde_json::Value = serde_json::from_str(&ret)
        .map_err(|err| PyValueError::new_err(format!("invalid sms payload: {err}")))?;
    py.detach(|| {
        catch_ffi_panic("login_by_sms failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result =
                rt.block_on(async { login::login_by_sms(code, payload, proxy.as_deref()).await });
            match result {
                Ok(_) => Ok(true),
                Err(_) => Ok(false),
            }
        })
    })
}

#[pyfunction]
fn get_qrcode(py: Python<'_>, proxy: Option<String>) -> PyResult<String> {
    py.detach(|| {
        catch_ffi_panic("get_qrcode failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result = rt.block_on(async { login::get_qrcode(proxy.as_deref()).await });
            match result {
                Ok(res) => Ok(res.to_string()),
                Err(err) => Err(PyRuntimeError::new_err(format!("{err}"))),
            }
        })
    })
}

#[pyfunction]
fn login_by_qrcode(py: Python<'_>, ret: String, proxy: Option<String>) -> PyResult<String> {
    let payload: serde_json::Value = serde_json::from_str(&ret)
        .map_err(|err| PyValueError::new_err(format!("invalid qrcode payload: {err}")))?;
    py.detach(|| {
        catch_ffi_panic("login_by_qrcode failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            rt.block_on(async {
                let info = Credential::new(proxy.as_deref())
                    .login_by_qrcode(payload)
                    .await?;
                let res = serde_json::to_string_pretty(&info)?;
                Ok::<_, anyhow::Error>(res)
            })
            .map_err(|err| PyRuntimeError::new_err(format!("{err:#?}")))
        })
    })
}

#[pyfunction]
fn login_by_web_cookies(
    py: Python<'_>,
    sess_data: String,
    bili_jct: String,
    proxy: Option<String>,
) -> PyResult<bool> {
    py.detach(|| {
        catch_ffi_panic("login_by_web_cookies failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result = rt.block_on(async {
                login::login_by_web_cookies(&sess_data, &bili_jct, proxy.as_deref()).await
            });
            match result {
                Ok(_) => Ok(true),
                Err(err) => Err(PyRuntimeError::new_err(format!("{err}"))),
            }
        })
    })
}

#[pyfunction]
fn login_by_web_qrcode(
    py: Python<'_>,
    sess_data: String,
    dede_user_id: String,
    proxy: Option<String>,
) -> PyResult<bool> {
    py.detach(|| {
        catch_ffi_panic("login_by_web_qrcode failed", || {
            let rt = tokio::runtime::Runtime::new()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let result = rt.block_on(async {
                login::login_by_web_qrcode(&sess_data, &dede_user_id, proxy.as_deref()).await
            });
            match result {
                Ok(_) => Ok(true),
                Err(err) => Err(PyRuntimeError::new_err(format!("{err}"))),
            }
        })
    })
}

fn extract_submit_result(resp: &ResponseData) -> (Option<u64>, Option<String>) {
    let Some(data) = resp.data.as_ref() else {
        return (None, None);
    };
    let aid = data
        .get("aid")
        .and_then(|v| v.as_u64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));
    let bvid = data
        .get("bvid")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    (aid, bvid)
}

#[allow(clippy::too_many_arguments)]
#[pyfunction]
#[pyo3(signature = (video_path, cookie_file, title, tid=171, tag="".to_string(), copyright=2, source="".to_string(), desc="".to_string(), dynamic="".to_string(), cover="".to_string(), dolby=0, lossless_music=0, no_reprint=0, charging_pay=0, up_close_reply=false, up_selection_reply=false, up_close_danmu=false, limit=3, desc_v2=vec![], dtime=None, line=None, extra_fields="".to_string(), submit=None, proxy=None, tid_v2=None))]
fn upload(
    py: Python<'_>,
    video_path: Vec<PathBuf>,
    cookie_file: PathBuf,
    title: String,
    tid: u16,
    tag: String,
    copyright: u8,
    source: String,
    desc: String,
    dynamic: String,
    cover: String,
    dolby: u8,
    lossless_music: u8,
    no_reprint: u8,
    charging_pay: u8,
    up_close_reply: bool,
    up_selection_reply: bool,
    up_close_danmu: bool,
    limit: usize,
    desc_v2: Vec<PyCredit>,
    dtime: Option<u32>,
    line: Option<UploadLine>,
    extra_fields: Option<String>,
    submit: Option<String>,
    proxy: Option<String>,
    tid_v2: Option<u32>,
) -> PyResult<Py<PyDict>> {
    let parsed_extra = parse_extra_fields(extra_fields.as_deref()).map_err(|e| {
        PyValueError::new_err(format!("extra_fields is not a valid JSON object: {e}"))
    })?;
    let (aid, bvid) = py.detach(|| {
        catch_ffi_panic("upload failed", || {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let local_time = tracing_subscriber::fmt::time::LocalTime::new(format_description!(
                "[year]-[month]-[day] [hour]:[minute]:[second]"
            ));
            let formatting_layer = tracing_subscriber::FmtSubscriber::builder()
                .with_timer(local_time.clone())
                .finish();
            let file_appender = tracing_appender::rolling::never("", "upload.log");
            let (non_blocking, _guard) = tracing_appender::non_blocking(file_appender);
            let file_layer = tracing_subscriber::fmt::layer()
                .with_ansi(false)
                .with_timer(local_time)
                .with_writer(non_blocking);

            let collector = formatting_layer.with(file_layer);

            tracing::subscriber::with_default(collector, || -> PyResult<(Option<u64>, Option<String>)> {
                let studio_pre = StudioPre::builder()
                    .video_path(video_path)
                    .cookie_file(cookie_file)
                    .line(line)
                    .limit(limit)
                    .title(title)
                    .tid(tid)
                    .tid_v2(tid_v2)
                    .tag(tag)
                    .copyright(copyright)
                    .source(source)
                    .desc(desc)
                    .dynamic(dynamic)
                    .cover(cover)
                    .dtime(dtime)
                    .dolby(dolby)
                    .lossless_music(lossless_music)
                    .no_reprint(no_reprint)
                    .charging_pay(charging_pay)
                    .up_close_reply(up_close_reply)
                    .up_selection_reply(up_selection_reply)
                    .up_close_danmu(up_close_danmu)
                    .desc_v2_credit(desc_v2)
                    .extra_fields(Some(parsed_extra))
                    .build();

                match rt.block_on(uploader::upload(
                    studio_pre,
                    submit.as_deref(),
                    proxy.as_deref(),
                )) {
                    Ok(resp) => Ok(extract_submit_result(&resp)),
                    Err(err) => Err(PyRuntimeError::new_err(format!(
                        "{}, {}",
                        err.root_cause(),
                        err
                    ))),
                }
            })
        })
    })?;

    let result = PyDict::new(py);
    if let Some(aid) = aid {
        result.set_item("aid", aid)?;
    }
    if let Some(bvid) = bvid {
        result.set_item("bvid", bvid)?;
    }
    Ok(result.unbind())
}

/// A Python module implemented in Rust.
#[pymodule]
fn stream_gears(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(upload, m)?)?;
    m.add_function(wrap_pyfunction!(download, m)?)?;
    m.add_function(wrap_pyfunction!(download_with_callback, m)?)?;
    m.add_function(wrap_pyfunction!(login_by_cookies, m)?)?;
    m.add_function(wrap_pyfunction!(send_sms, m)?)?;
    m.add_function(wrap_pyfunction!(login_by_qrcode, m)?)?;
    m.add_function(wrap_pyfunction!(get_qrcode, m)?)?;
    m.add_function(wrap_pyfunction!(login_by_sms, m)?)?;
    m.add_function(wrap_pyfunction!(login_by_web_cookies, m)?)?;
    m.add_function(wrap_pyfunction!(login_by_web_qrcode, m)?)?;
    m.add_class::<UploadLine>()?;
    m.add_class::<PySegment>()?;
    Ok(())
}

/// `None`、空串或只含空白视为没有额外字段；其余必须是合法 JSON 对象。
fn parse_extra_fields(s: Option<&str>) -> serde_json::Result<HashMap<String, serde_json::Value>> {
    match s.map(str::trim) {
        None | Some("") => Ok(HashMap::new()),
        Some(value) => serde_json::from_str(value),
    }
}

#[cfg(test)]
mod tests {
    use super::{catch_panic_with_reason, extract_submit_result, parse_extra_fields};
    use biliup::uploader::bilibili::ResponseData;
    use serde_json::json;

    #[test]
    fn missing_or_blank_extra_fields_are_empty() {
        assert!(parse_extra_fields(None).unwrap().is_empty());
        assert!(parse_extra_fields(Some("")).unwrap().is_empty());
        assert!(parse_extra_fields(Some("  \n")).unwrap().is_empty());
    }

    #[test]
    fn extra_fields_json_object_is_parsed() {
        let fields = parse_extra_fields(Some(r#"{"a": 1, "b": {"c": "d"}}"#)).unwrap();
        assert_eq!(fields.len(), 2);
        assert_eq!(fields["a"], json!(1));
        assert_eq!(fields["b"], json!({"c": "d"}));
    }

    #[test]
    fn malformed_extra_fields_are_rejected() {
        for input in [r#"{"a":1,}"#, "{", "[1, 2]", "null", "1", r#""a""#] {
            assert!(parse_extra_fields(Some(input)).is_err(), "{input}");
        }
    }

    #[test]
    fn catch_panic_extracts_str_and_string_payloads() {
        let err1 = catch_panic_with_reason::<()>(|| panic!("static boom")).unwrap_err();
        assert_eq!(err1, "static boom");

        let err2 = catch_panic_with_reason::<()>(|| panic!("owned {}", 42)).unwrap_err();
        assert_eq!(err2, "owned 42");
    }

    #[test]
    fn extract_submit_result_reads_aid_and_bvid() {
        let resp: ResponseData = serde_json::from_value(json!({
            "code": 0,
            "message": "0",
            "ttl": 1,
            "data": {
                "aid": 117830481676975u64,
                "bvid": "BV1xx411c7mD"
            }
        }))
        .unwrap();
        assert_eq!(
            extract_submit_result(&resp),
            (Some(117830481676975u64), Some("BV1xx411c7mD".to_string()))
        );

        let empty_resp: ResponseData = serde_json::from_value(json!({
            "code": 0,
            "message": "0",
            "data": null
        }))
        .unwrap();
        assert_eq!(extract_submit_result(&empty_resp), (None, None));
    }
}
