use crate::{ReqwestClientBuilderExt, retry};
use rand::Rng;
use reqwest::header::HeaderMap;
use reqwest::{Response, header};
use reqwest_cookie_store::CookieStoreMutex;
use reqwest_middleware::{ClientBuilder, ClientWithMiddleware};
use reqwest_retry::RetryTransientMiddleware;
use reqwest_retry::policies::ExponentialBackoff;
use std::sync::Arc;
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct StatelessClient {
    pub client: reqwest::Client,
    pub client_with_middleware: ClientWithMiddleware,
    pub headers: HeaderMap,
}

impl StatelessClient {
    pub fn new(headers: HeaderMap, proxy: Option<&str>) -> Self {
        let client = reqwest::Client::proxy_builder(proxy)
            .user_agent("Mozilla/5.0 (X11; Linux x86_64; rv:60.1) Gecko/20100101 Firefox/60.1")
            .default_headers(headers)
            // .timeout(Duration::new(60, 0))
            .connect_timeout(Duration::from_secs(60))
            .build()
            .unwrap();
        let retry_policy = ExponentialBackoff::builder().build_with_max_retries(5);
        let client_with_middleware = ClientBuilder::new(client.clone())
            // Retry failed requests.
            .with(RetryTransientMiddleware::new_with_policy(retry_policy))
            .build();
        Self {
            client,
            client_with_middleware,
            headers: HeaderMap::new(),
        }
    }

    pub fn with_proxy(proxy: Option<&str>) -> Self {
        Self::new(HeaderMap::new(), proxy)
    }

    pub async fn retryable(&self, url: &str) -> reqwest::Result<Response> {
        let resp = retry(|| {
            self.client
                .get(url)
                .headers(self.headers.clone())
                // .timeout(Duration::MAX)
                // .header(ACCEPT, "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
                // .header(ACCEPT_ENCODING, "gzip, deflate")
                // .header(ACCEPT_LANGUAGE, "zh-CN,zh;q=0.8,en-US;q=0.5,en;q=0.3")
                // .header(USER_AGENT, "Mozilla/5.0 (X11; Linux x86_64; rv:38.0) Gecko/20100101 Firefox/38.0 Iceweasel/38.2.1")
                // .headers(headers.clone())
                .send()
        })
        .await?;
        resp.error_for_status_ref()?;
        Ok(resp)
    }
}

#[derive(Debug)]
pub struct StatefulClient {
    pub client: reqwest::Client,
    pub cookie_store: Arc<CookieStoreMutex>,
    pub buvid: String,
}

impl StatefulClient {
    pub fn new(headers: HeaderMap, proxy: Option<&str>) -> Self {
        let cookie_store = reqwest_cookie_store::CookieStore::default();
        let cookie_store = CookieStoreMutex::new(cookie_store);
        let cookie_store = Arc::new(cookie_store);
        StatefulClient {
            client: reqwest::Client::proxy_builder(proxy)
                .cookie_provider(std::sync::Arc::clone(&cookie_store))
                .user_agent(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/63.0.3239.108",
                )
                .default_headers(headers)
                .connect_timeout(Duration::from_secs(60))
                // .timeout(Duration::new(60, 0))
                .build()
                .unwrap(),
            cookie_store,
            buvid: generate_buvid(),
        }
    }
}

impl Default for StatelessClient {
    fn default() -> Self {
        Self::new(header::HeaderMap::new(), None)
    }
}

// ref: https://github.com/SocialSisterYi/bilibili-API-collect
fn generate_buvid() -> String {
    let mut rng = rand::thread_rng();

    let dummy_md5 = (0..32).map(|_| rng.gen_range(0..0xf)).collect::<Vec<u8>>();
    let prefix = [2, 12, 22].map(|i| dummy_md5[i]);

    let hash_string = [prefix.as_slice(), dummy_md5.as_slice()]
        .map(|array| {
            array
                .iter()
                .map(|n| format!("{n:X}"))
                .collect::<Vec<_>>()
                .join("")
        })
        .join("");

    format!("Y{hash_string}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::OsString;
    use std::sync::Mutex;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio_rustls::TlsAcceptor;
    use tokio_rustls::rustls::ServerConfig;

    static ENV_LOCK: Mutex<()> = Mutex::new(());

    struct EnvVarGuard {
        key: &'static str,
        prev: Option<OsString>,
    }

    impl EnvVarGuard {
        fn set<V: AsRef<std::ffi::OsStr>>(key: &'static str, value: Option<V>) -> Self {
            let prev = std::env::var_os(key);
            // SAFETY: Guarded by ENV_LOCK across tests in this module.
            unsafe {
                match value {
                    Some(v) => std::env::set_var(key, v.as_ref()),
                    None => std::env::remove_var(key),
                }
            }
            Self { key, prev }
        }

        fn unset(key: &'static str) -> Self {
            Self::set::<&std::ffi::OsStr>(key, None)
        }
    }

    fn loopback_proxy_bypass_guards() -> Vec<EnvVarGuard> {
        vec![
            EnvVarGuard::unset("HTTP_PROXY"),
            EnvVarGuard::unset("http_proxy"),
            EnvVarGuard::unset("HTTPS_PROXY"),
            EnvVarGuard::unset("https_proxy"),
            EnvVarGuard::unset("ALL_PROXY"),
            EnvVarGuard::unset("all_proxy"),
            EnvVarGuard::set("NO_PROXY", Some("127.0.0.1,localhost")),
            EnvVarGuard::set("no_proxy", Some("127.0.0.1,localhost")),
        ]
    }

    impl Drop for EnvVarGuard {
        fn drop(&mut self) {
            // SAFETY: Guarded by ENV_LOCK across tests in this module.
            unsafe {
                match &self.prev {
                    Some(v) => std::env::set_var(self.key, v),
                    None => std::env::remove_var(self.key),
                }
            }
        }
    }

    #[test]
    fn reqwest_native_and_webpki_roots_features_enabled() {
        let _lock = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // Compile-time + runtime regression guard: both `rustls-tls-native-roots`
        // and `rustls-tls` (webpki roots) must remain enabled on `reqwest`.
        let client = reqwest::Client::builder()
            .tls_built_in_native_certs(true)
            .tls_built_in_webpki_certs(true)
            .build();
        assert!(client.is_ok(), "reqwest client with native + webpki roots should build");

        let _stateless = StatelessClient::default();
        let _stateful = StatefulClient::new(HeaderMap::new(), None);
    }

    #[tokio::test]
    async fn clients_trust_custom_ca_via_ssl_cert_file() {
        use rcgen::{BasicConstraints, CertificateParams, DnType, IsCa, KeyPair, SanType};
        use rustls_pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};

        // 1. Generate an ephemeral self-signed CA + localhost/127.0.0.1 leaf certificate.
        let mut ca_params = CertificateParams::default();
        ca_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        ca_params
            .distinguished_name
            .push(DnType::CommonName, "biliup-test-ca");
        let ca_key = KeyPair::generate().expect("generate CA key");
        let ca_cert = ca_params.self_signed(&ca_key).expect("self-sign CA");

        let mut leaf_params = CertificateParams::new(vec!["localhost".to_string()])
            .expect("leaf params");
        leaf_params
            .subject_alt_names
            .push(SanType::IpAddress(std::net::IpAddr::V4(
                std::net::Ipv4Addr::LOCALHOST,
            )));
        let leaf_key = KeyPair::generate().expect("generate leaf key");
        let leaf_cert = leaf_params
            .signed_by(&leaf_key, &ca_cert, &ca_key)
            .expect("sign leaf cert");

        // 2. Start a minimal local TLS server serving HTTP/1.1 200 OK.
        #[allow(deprecated)]
        let crypto_provider = tokio_rustls::rustls::crypto::ring::default_provider();
        let server_cfg = ServerConfig::builder_with_provider(Arc::new(crypto_provider))
        .with_safe_default_protocol_versions()
        .expect("protocol versions")
        .with_no_client_auth()
        .with_single_cert(
            vec![
                CertificateDer::from(leaf_cert.der().to_vec()),
                CertificateDer::from(ca_cert.der().to_vec()),
            ],
            PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(leaf_key.serialize_der())),
        )
        .expect("build rustls ServerConfig");
        let acceptor = TlsAcceptor::from(Arc::new(server_cfg));
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind local TLS listener");
        let addr = listener.local_addr().expect("local_addr");

        let server_task = tokio::spawn(async move {
            for _ in 0..3 {
                if let Ok((stream, _)) = listener.accept().await {
                    let acceptor = acceptor.clone();
                    tokio::spawn(async move {
                        if let Ok(mut tls_stream) = acceptor.accept(stream).await {
                            let mut buf = [0u8; 1024];
                            let _ = tls_stream.read(&mut buf).await;
                            let _ = tls_stream
                                .write_all(
                                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok",
                                )
                                .await;
                            let _ = tls_stream.shutdown().await;
                        }
                    });
                }
            }
        });

        let ca_file = std::env::temp_dir().join(format!(
            "biliup_test_ca_{}.pem",
            std::process::id()
        ));
        std::fs::write(&ca_file, ca_cert.pem()).expect("write temp CA PEM");

        let url = format!("https://127.0.0.1:{}/", addr.port());

        // 3. Verify TLS handshake behavior with and without SSL_CERT_FILE.
        // Note: `reqwest::Client::build()` snapshots native roots synchronously, so
        // `ENV_LOCK` and `EnvVarGuard` are strictly scoped to synchronous construction
        // and released before any `.await` (preventing both env races and await_holding_lock).
        let result: Result<(), String> = (async {
            // Without SSL_CERT_FILE: unknown self-signed CA must be rejected.
            // Simulate a host environment with an unreachable proxy to verify
            // `loopback_proxy_bypass_guards` isolates loopback client construction.
            let untrusted_client = {
                let _lock = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
                let _outer_proxy = EnvVarGuard::set("HTTPS_PROXY", Some("http://127.0.0.1:9"));
                let _outer_no_proxy_upper = EnvVarGuard::unset("NO_PROXY");
                let _outer_no_proxy_lower = EnvVarGuard::unset("no_proxy");
                let _proxy_bypass = loopback_proxy_bypass_guards();
                let _cert_guard = EnvVarGuard::unset("SSL_CERT_FILE");
                StatelessClient::default()
            };
            let res = untrusted_client.client.get(&url).send().await;
            if res.is_ok() {
                return Err("expected TLS handshake to reject untrusted self-signed CA".into());
            }

            // With SSL_CERT_FILE: both StatelessClient and StatefulClient must trust the custom CA.
            let (stateless, stateful) = {
                let _lock = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
                let _outer_proxy = EnvVarGuard::set("HTTPS_PROXY", Some("http://127.0.0.1:9"));
                let _outer_no_proxy_upper = EnvVarGuard::unset("NO_PROXY");
                let _outer_no_proxy_lower = EnvVarGuard::unset("no_proxy");
                let _proxy_bypass = loopback_proxy_bypass_guards();
                let _cert_guard = EnvVarGuard::set("SSL_CERT_FILE", Some(&ca_file));
                (
                    StatelessClient::default(),
                    StatefulClient::new(HeaderMap::new(), None),
                )
            };
            let resp1 = stateless
                .client
                .get(&url)
                .send()
                .await
                .map_err(|e| format!("StatelessClient failed with SSL_CERT_FILE: {e}"))?;
            if resp1.status() != reqwest::StatusCode::OK {
                return Err(format!("unexpected status from StatelessClient: {}", resp1.status()));
            }
            let body1 = resp1.text().await.map_err(|e| e.to_string())?;
            if body1 != "ok" {
                return Err(format!("unexpected body from StatelessClient: {body1}"));
            }

            let resp2 = stateful
                .client
                .get(&url)
                .send()
                .await
                .map_err(|e| format!("StatefulClient failed with SSL_CERT_FILE: {e}"))?;
            if resp2.status() != reqwest::StatusCode::OK {
                return Err(format!("unexpected status from StatefulClient: {}", resp2.status()));
            }
            let body2 = resp2.text().await.map_err(|e| e.to_string())?;
            if body2 != "ok" {
                return Err(format!("unexpected body from StatefulClient: {body2}"));
            }
            Ok(())
        })
        .await;

        let _ = std::fs::remove_file(&ca_file);
        server_task.abort();
        result.expect("custom CA TLS verification failed");
    }
}
