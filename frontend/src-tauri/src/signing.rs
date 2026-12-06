//! The app principal's signing on the Tauri side (stage 3 A3; docs/v3-collector-channel.md §3.4 and §3.5).
//!
//! The collector creates `%LOCALAPPDATA%\MissionControl\app-secret` (64 lower-case hex characters and an optional
//! newline; the key is the 32 decoded bytes). This module reads it ONCE, the first time a command needs it, and keeps the
//! key in Rust memory: the webview gets a signing call and a verifying call, never the key. A missing or malformed file
//! fails closed (every call errors with a fixed text). Nothing here logs, prints or returns the key, and nothing puts it
//! in an environment variable.
//!
//! Request:  `X-MC-Auth: v1.<ts_ms 13 digits>.<nonce 32 hex>.<mac 64 hex>`,
//!           mac = HMAC-SHA256(key, "mc-api-req-v1\0" ts \0 nonce \0 METHOD \0 raw path \0 hex(sha256(body))).
//! Answer:   `X-MC-Auth-Response: hex(HMAC-SHA256(key, "mc-api-resp-v1\0" nonce \0 status \0 hex(sha256(body))))`.

use hmac::{Hmac, Mac};
use sha2::Sha256;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

type HmacSha256 = Hmac<Sha256>;

/// The exact (method, path without its query) pairs the webview may get a signature for: the signed routes server.py
/// serves, and nothing else (review S4). A prefix would let the webview sign for any future route under it.
const SIGNABLE: &[(&str, &str)] = &[
    ("GET", "/api/agents/live"),
    ("GET", "/api/agents/attention"),
    ("GET", "/api/agents/usage"),
    ("GET", "/api/agents/health"),
    ("POST", "/api/agents/wipe"),
    ("POST", "/api/agents/stream-ticket"),
    ("GET", "/api/agents/projects"),  // A3b
    ("POST", "/api/agents/settings"), // A3b
    ("GET", "/api/agents/autostart"), // A7: the start-at-logon switch's status
    ("POST", "/api/agents/autostart"), // A7: enable / disable / repair / start
    ("GET", "/api/agents/run"),        // B6a: one run's detail (?id=<uuid>&privacy=)
    ("GET", "/api/agents/launches"),         // B7: launched runs, limits, launch settings
    ("POST", "/api/agents/launch/prepare"),  // B7: a launch request -> launch id, nonce, summary
    ("POST", "/api/agents/launch/commit"),   // B7: the prepared launch + the Hello proof
    ("POST", "/api/agents/launch/stop"),     // B7: stop a launched run (no proof)
    ("POST", "/api/agents/launch/settings"), // B7: Settings -> Launch (limits, ref, repos)
    ("POST", "/api/agents/launch/options"),          // B8a: the launch dialog's templates and brief names (read only)
    ("POST", "/api/agents/launch/settings/prepare"), // B8a: a settings change that needs Hello -> id, nonce, summary
    ("POST", "/api/agents/launch/settings/commit"),  // B8a: the prepared settings change + the Hello proof
    ("POST", "/api/agents/launch/requests/dismiss"), // B8c: dismiss one open launch request, or all (no proof)
    ("GET", "/api/agents/presence"),            // B1: the collector's Hello key (fingerprint, date, off reason, alerts)
    ("POST", "/api/agents/presence/challenge"), // B1: a nonce for enrol-with-the-current-key or remove
    ("POST", "/api/agents/presence/enrol"),     // B1: the first key, or one signed by the current key
    ("POST", "/api/agents/presence/remove"),    // B1: remove, with a Hello proof by the current key
    ("POST", "/api/agents/diag"),      // HC-lag: the change notices' counters (counts only)
    ("GET", "/api/agents/datasets"),   // B8b: the datasets the kept scores name, with their counts
    ("GET", "/api/agents/loops"),              // C5b: the loops list
    ("POST", "/api/agents/loops/options"),     // C5b: guided setup's choices (read only)
    ("POST", "/api/agents/loops/pin"),         // C5b: pin the loop repo's tree for the summary
    ("POST", "/api/agents/loops/prepare"),     // C5b: a loop start -> id, nonce, summary
    ("POST", "/api/agents/loops/commit"),      // C5b: the prepared start + the Hello proof
    ("POST", "/api/agents/loops/card/prepare"), // C5b: a promotion card decision -> id, nonce, summary
    ("POST", "/api/agents/loops/card/commit"), // C5b: the prepared decision + the Hello proof
    ("POST", "/api/agents/loops/stop"),        // C5b: stop a loop (no proof)
    ("POST", "/api/agents/loops/lineage"),     // 5.2 D1: one loop repo's lasting version history (read only)
    ("POST", "/api/agents/loops/timeline"),    // 5.2 D1: every loop's versions, approvals and stops (read only)
    ("POST", "/api/agents/loops/promote/prepare"), // 5.2 D3: a go-live, revert or shadow start -> id, nonce, summary
    ("POST", "/api/agents/loops/promote/commit"),  // 5.2 D3: the prepared move + the Hello proof (its own purpose)
    ("POST", "/api/agents/loops/shadow/stop"),     // 5.2 D3: end a shadow early (no proof: nothing goes live)
    ("POST", "/api/agents/loops/next-action"),     // 5.2 D4: what the user did next after advice (a fixed word, no proof)
    ("POST", "/api/agents/loops/ab/prepare"),      // 5.2 D5: an A/B of two versions -> id, nonce, summary (mc-ab-v1)
    ("POST", "/api/agents/loops/ab/commit"),       // 5.2 D5: the prepared A/B + the Hello proof (its own purpose)
    ("POST", "/api/agents/loops/ab/stop"),         // 5.2 D5: end an A/B early (no proof: nothing in any loop changes)
];

/// The routes with one path segment that is a loop run id: (method, the route up to and including its last `/`). The
/// segment must be one run id in the server's own shape (core/agents/loop_runner.py RUN_ID_RX:
/// `[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}`), and never `..`: no further `/`, no `%`, nothing empty or over 80 characters.
/// test_signable_parity.py reads this list as `<route>{run_id}`.
const SIGNABLE_RUN_ID: &[(&str, &str)] = &[
    ("GET", "/api/agents/loops/"), // C5b: one loop's page (`/api/agents/loops/{run_id}`)
];
const MAX_RUN_ID: usize = 80;
const MAX_PATH: usize = 256;
/// A missing secret (the collector has not run yet) is looked for again, at most this often (review S7). A malformed or
/// unreadable one is not: it stays failed until the app restarts.
const RETRY_MISSING: Duration = Duration::from_secs(10);
/// The well-known demo key (core/agents/api.py DEMO_KEY, frontend/src/api/agentsSigner.ts). Only a debug build can sign
/// with it (the demo signer is debug-only, so a release binary cannot, whatever its environment says: review S6). Every
/// build knows it to REFUSE it: an app-secret file holding the public demo key is no secret (A8 review, as
/// core/agents/channel.py's ensure_secret does on the Python side).
const DEMO_KEY_HEX: &[u8] = concat!("2ee9135b562ba25607ed6c", "1aac4af2a38cbf49c42648", "d2e1ac705d69995d4fae").as_bytes();
const _: () = assert!(DEMO_KEY_HEX.len() == 64);

fn signable(method: &str, path: &str) -> bool {
    let route = path.split_once('?').map_or(path, |(route, _)| route);
    SIGNABLE.iter().any(|(m, r)| *m == method && *r == route)
        || SIGNABLE_RUN_ID.iter().any(|(m, prefix)| *m == method && route.strip_prefix(prefix).is_some_and(is_run_id))
}

/// One loop run id as the server accepts it (RUN_ID_RX), never containing `..`.
fn is_run_id(id: &str) -> bool {
    let bytes = id.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= MAX_RUN_ID
        && bytes[0].is_ascii_alphanumeric()
        && bytes.iter().all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(b))
        && !id.contains("..")
}

/// A fixed, value-free error: which check failed, never a path or a byte of the file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SignError {
    NoFolder,
    Missing,
    Unreadable,
    Malformed,
    BadInput,
}

impl SignError {
    pub fn as_str(&self) -> &'static str {
        match self {
            SignError::NoFolder => "app secret: LOCALAPPDATA is not set",
            SignError::Missing => "app secret: missing (start the collector once)",
            SignError::Unreadable => "app secret: unreadable",
            SignError::Malformed => "app secret: malformed",
            SignError::BadInput => "signing: invalid input",
        }
    }
}

pub struct Signer {
    key: [u8; 32],
}

impl std::fmt::Debug for Signer {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Signer { key: <hidden> }") // never print the key, even in a debug dump
    }
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        _ => None, // upper case is refused, as the Python side does (`[0-9a-f]{64}`)
    }
}

fn is_lower_hex(text: &str, len: usize) -> bool {
    text.len() == len && text.bytes().all(|b| hex_value(b).is_some())
}

fn to_hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 15) as usize] as char);
    }
    out
}

impl Signer {
    /// The key from the file's bytes: exactly 64 lower-case hex characters, one trailing "\n" allowed.
    pub fn from_file_bytes(raw: &[u8]) -> Result<Signer, SignError> {
        let text = raw.strip_suffix(b"\n").unwrap_or(raw);
        if text.len() != 64 {
            return Err(SignError::Malformed);
        }
        let mut key = [0u8; 32];
        for (i, pair) in text.chunks(2).enumerate() {
            match (hex_value(pair[0]), hex_value(pair[1])) {
                (Some(high), Some(low)) => key[i] = (high << 4) | low,
                _ => return Err(SignError::Malformed),
            }
        }
        Ok(Signer { key })
    }

    pub fn load(path: &Path) -> Result<Signer, SignError> {
        let raw = match std::fs::read(path) {
            Ok(raw) => raw,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Err(SignError::Missing),
            Err(_) => return Err(SignError::Unreadable),
        };
        if raw.len() > 130 {
            return Err(SignError::Malformed);
        }
        let signer = Signer::from_file_bytes(&raw)?;
        match Signer::from_file_bytes(DEMO_KEY_HEX) {
            Ok(demo) if demo.key == signer.key => Err(SignError::Malformed), // the public demo key: fail closed
            _ => Ok(signer),
        }
    }

    fn mac(&self, parts: &[&[u8]]) -> String {
        let mut mac = HmacSha256::new_from_slice(&self.key).expect("HMAC takes any key length");
        for (i, part) in parts.iter().enumerate() {
            if i > 0 {
                mac.update(b"\0");
            }
            mac.update(part);
        }
        to_hex(&mac.finalize().into_bytes())
    }

    /// The `X-MC-Auth` value for one request at `ts_ms` with `nonce` (32 lower-case hex). Inputs are checked here, not
    /// trusted from the webview: (method, path without the query) is one of SIGNABLE, the body hash is 64 hex.
    pub fn sign_request_at(&self, method: &str, path: &str, body_sha256_hex: &str, ts_ms: u64, nonce: &str) -> Result<String, SignError> {
        let method = method.to_ascii_uppercase();
        let path_ok = signable(&method, path) && path.len() <= MAX_PATH && path.bytes().all(|b| (0x21..0x7f).contains(&b));
        if !path_ok || !is_lower_hex(body_sha256_hex, 64) || !is_lower_hex(nonce, 32) {
            return Err(SignError::BadInput);
        }
        let ts = format!("{ts_ms:013}");
        if ts.len() != 13 {
            return Err(SignError::BadInput);
        }
        let mac = self.mac(&[b"mc-api-req-v1", ts.as_bytes(), nonce.as_bytes(), method.as_bytes(), path.as_bytes(), body_sha256_hex.as_bytes()]);
        Ok(format!("v1.{ts}.{nonce}.{mac}"))
    }

    /// True only for the server's proof over (the request's nonce, the status, the body's hash). Constant time.
    pub fn verify_response(&self, nonce: &str, status: u16, body_sha256_hex: &str, proof: &str) -> bool {
        if !is_lower_hex(nonce, 32) || !is_lower_hex(body_sha256_hex, 64) || !is_lower_hex(proof, 64) {
            return false;
        }
        let mut expected = [0u8; 32];
        for (i, pair) in proof.as_bytes().chunks(2).enumerate() {
            expected[i] = (hex_value(pair[0]).unwrap_or(0) << 4) | hex_value(pair[1]).unwrap_or(0);
        }
        let mut mac = HmacSha256::new_from_slice(&self.key).expect("HMAC takes any key length");
        let status = status.to_string();
        for (i, part) in [b"mc-api-resp-v1".as_slice(), nonce.as_bytes(), status.as_bytes(), body_sha256_hex.as_bytes()].iter().enumerate() {
            if i > 0 {
                mac.update(b"\0");
            }
            mac.update(part);
        }
        mac.verify_slice(&expected).is_ok() // hmac's own constant-time comparison
    }
}

/// `%LOCALAPPDATA%\MissionControl\app-secret`.
pub fn secret_path(local_app_data: Option<&str>) -> Result<PathBuf, SignError> {
    match local_app_data {
        Some(base) if !base.is_empty() => Ok(Path::new(base).join("MissionControl").join("app-secret")),
        _ => Err(SignError::NoFolder),
    }
}

fn random_nonce() -> Result<String, SignError> {
    let mut bytes = [0u8; 16]; // 128 bits from the OS RNG (std has no public CSPRNG; no new crate)
    os_random(&mut bytes)?;
    Ok(to_hex(&bytes))
}

#[cfg(windows)]
fn os_random(buf: &mut [u8]) -> Result<(), SignError> {
    #[link(name = "bcrypt")]
    extern "system" {
        fn BCryptGenRandom(algorithm: *mut core::ffi::c_void, buffer: *mut u8, count: u32, flags: u32) -> i32;
    }
    const BCRYPT_USE_SYSTEM_PREFERRED_RNG: u32 = 0x0000_0002;
    // SAFETY: a valid, writable buffer of `count` bytes; a null algorithm handle with the system-preferred flag.
    let status = unsafe { BCryptGenRandom(std::ptr::null_mut(), buf.as_mut_ptr(), buf.len() as u32, BCRYPT_USE_SYSTEM_PREFERRED_RNG) };
    if status == 0 {
        Ok(())
    } else {
        Err(SignError::BadInput)
    }
}

#[cfg(not(windows))]
fn os_random(buf: &mut [u8]) -> Result<(), SignError> {
    use std::io::Read;
    std::fs::File::open("/dev/urandom").and_then(|mut f| f.read_exact(buf)).map_err(|_| SignError::BadInput)
}

fn now_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis() as u64).unwrap_or(0)
}

/// Whether this app signs with the demo key: a debug build told to run the demo server, and nothing else (review S6).
/// `from_env` passes `cfg!(debug_assertions)`, and the key itself is only compiled into debug builds.
pub fn wants_demo_key(debug_build: bool, backend: Option<&str>) -> bool {
    debug_build && backend == Some("demo")
}

struct Loaded {
    result: Option<Result<Arc<Signer>, SignError>>,
    tried_at: Option<Instant>,
}

/// The app's one signer, read on the first call and kept for the process lifetime. A missing secret is looked for again
/// at most every RETRY_MISSING (the collector may create it after the app starts); any other failure is kept (fail
/// closed: a restart reads the file again).
pub struct AppSigner {
    state: Mutex<Loaded>,
    path: Result<PathBuf, SignError>,
}

impl AppSigner {
    pub fn from_env() -> AppSigner {
        // Two gates: the selector is false in a release build, and the demo signer does not exist there at all.
        if wants_demo_key(cfg!(debug_assertions), std::env::var("DASHBOARD_BACKEND").ok().as_deref()) {
            #[cfg(debug_assertions)]
            return AppSigner::demo();
        }
        AppSigner::at(secret_path(std::env::var("LOCALAPPDATA").ok().as_deref()))
    }

    pub fn at(path: Result<PathBuf, SignError>) -> AppSigner {
        AppSigner { state: Mutex::new(Loaded { result: None, tried_at: None }), path }
    }

    #[cfg(debug_assertions)]
    fn demo() -> AppSigner {
        let signer = Signer::from_file_bytes(DEMO_KEY_HEX).map(Arc::new);
        AppSigner { state: Mutex::new(Loaded { result: Some(signer), tried_at: None }), path: Err(SignError::NoFolder) }
    }

    fn signer_at(&self, now: Instant) -> Result<Arc<Signer>, SignError> {
        let mut state = self.state.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let retry = match (&state.result, state.tried_at) {
            (None, _) => true,
            (Some(Err(SignError::Missing)), Some(at)) => now.saturating_duration_since(at) >= RETRY_MISSING,
            _ => false,
        };
        if retry {
            state.result = Some(match &self.path {
                Ok(path) => Signer::load(path).map(Arc::new),
                Err(error) => Err(error.clone()),
            });
            state.tried_at = Some(now);
        }
        state.result.clone().unwrap_or(Err(SignError::Missing))
    }

    fn signer(&self) -> Result<Arc<Signer>, SignError> {
        self.signer_at(Instant::now())
    }

    pub fn sign(&self, method: &str, path: &str, body_sha256_hex: &str) -> Result<String, SignError> {
        let signer = self.signer()?;
        signer.sign_request_at(method, path, body_sha256_hex, now_ms(), &random_nonce()?)
    }

    pub fn verify(&self, nonce: &str, status: u16, body_sha256_hex: &str, proof: &str) -> bool {
        self.signer().map(|s| s.verify_response(nonce, status, body_sha256_hex, proof)).unwrap_or(false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const VECTORS: &str = include_str!("signing_vectors.json");

    fn vectors() -> serde_json::Value {
        serde_json::from_str(VECTORS).expect("the committed vectors parse")
    }

    fn signer_for(doc: &serde_json::Value, name: &str) -> Signer {
        Signer::from_file_bytes(doc["keys"][name].as_str().unwrap().as_bytes()).unwrap()
    }

    #[test]
    fn signs_exactly_like_the_python_channel() {
        let doc = vectors();
        let cases = doc["cases"].as_array().unwrap();
        assert!(cases.len() >= 10);
        for case in cases {
            let signer = signer_for(&doc, case["key"].as_str().unwrap());
            let header = signer
                .sign_request_at(
                    case["method"].as_str().unwrap(),
                    case["path"].as_str().unwrap(),
                    case["body_sha256"].as_str().unwrap(),
                    case["ts_ms"].as_u64().unwrap(),
                    case["nonce"].as_str().unwrap(),
                )
                .unwrap();
            assert_eq!(header, case["header"].as_str().unwrap());
        }
    }

    #[test]
    fn verifies_the_python_proofs_and_nothing_else() {
        let doc = vectors();
        for case in doc["cases"].as_array().unwrap() {
            let signer = signer_for(&doc, case["key"].as_str().unwrap());
            let other = signer_for(&doc, if case["key"] == "test" { "demo" } else { "test" });
            let (nonce, body, proof) = (case["nonce"].as_str().unwrap(), case["response_body_sha256"].as_str().unwrap(), case["proof"].as_str().unwrap());
            assert!(signer.verify_response(nonce, 200, body, proof));
            assert!(signer.verify_response(nonce, 401, body, case["proof_if_401"].as_str().unwrap()));
            assert!(!signer.verify_response(nonce, 401, body, proof), "the status is bound");
            assert!(!other.verify_response(nonce, 200, body, proof), "another key");
            let mut other_nonce = nonce.to_string();
            other_nonce.replace_range(0..1, if nonce.starts_with('0') { "1" } else { "0" });
            assert!(!signer.verify_response(&other_nonce, 200, body, proof), "the nonce is bound");
            let other_body = "0".repeat(64);
            assert!(!signer.verify_response(nonce, 200, &other_body, proof), "the body is bound");
            assert!(!signer.verify_response(nonce, 200, body, &proof.to_uppercase()), "upper case is not the proof");
            assert!(!signer.verify_response(nonce, 200, body, ""), "a missing proof is no answer");
            assert!(!signer.verify_response(nonce, 200, body, &proof[..63]));
        }
    }

    #[test]
    fn signs_only_the_exact_routes_server_py_serves() {
        let doc = vectors();
        let signer = signer_for(&doc, "test");
        let body = concat!("e3b0c44298fc1c149afbf4", "c8996fb92427ae41e4649b", "934ca495991b7852b855");
        let nonce = concat!("0123456789abcdef012345", "6789abcdef");
        for (method, path) in [
            ("GET", "/api/agents/live"),
            ("GET", "/api/agents/live?privacy=full"),
            ("get", "/api/agents/attention?privacy=off"),
            ("GET", "/api/agents/usage?privacy=semi"),
            ("GET", "/api/agents/health"),
            ("POST", "/api/agents/wipe"),
            ("POST", "/api/agents/stream-ticket"),
            ("GET", "/api/agents/projects?privacy=off"),
            ("POST", "/api/agents/settings"),
            ("GET", "/api/agents/autostart"),
            ("POST", "/api/agents/autostart"),
            ("GET", "/api/agents/run?id=0a1b2c3d-0000-4000-8000-000000000001&privacy=off"), // B6a
            ("GET", "/api/agents/run"),
            ("GET", "/api/agents/presence"), // B1
            ("POST", "/api/agents/presence/challenge"),
            ("POST", "/api/agents/presence/enrol"),
            ("POST", "/api/agents/presence/remove"),
            ("POST", "/api/agents/diag"), // HC-lag
            ("GET", "/api/agents/datasets?privacy=off"), // B8b
        ] {
            assert!(signer.sign_request_at(method, path, body, 1, nonce).is_ok(), "{method} {path}");
        }
        for (method, path) in [
            ("POST", "/api/agents/live"),
            ("GET", "/api/agents/wipe"),
            ("GET", "/api/agents/stream-ticket"),
            ("GET", "/api/agents/stream"),
            ("GET", "/api/agents/stream?ticket=x"),
            ("GET", "/api/agents/"),
            ("GET", "/api/agents/other"),
            ("POST", "/api/agents/wipe/"),
            ("POST", "/api/agents/wipe2"),
            ("GET", "/api/agents/live/../wipe"),
            ("GET", "/api/agents/LIVE"),
            ("GET", "/api/agents//live"),
            ("POST", "/api/agents/projects"),
            ("GET", "/api/agents/settings"),
            ("POST", "/api/agents/settings/"),
            ("PUT", "/api/agents/autostart"),
            ("POST", "/api/agents/autostart/"),
            ("GET", "/api/agents/autostart/enable"),
            ("POST", "/api/agents/run"),
            ("GET", "/api/agents/run/"),
            ("GET", "/api/agents/runs?id=x"),
            ("POST", "/api/agents/presence"), // B1
            ("GET", "/api/agents/presence/enrol"),
            ("POST", "/api/agents/presence/"),
            ("POST", "/api/agents/presence/sign"),
            ("GET", "/presence"),
            ("GET", "/api/agents/diag"), // HC-lag: POST only
            ("POST", "/api/agents/diag/"),
            ("GET", "/health"),
            ("POST", "/wipe"),
            ("GET", "api/agents/live"),
        ] {
            assert_eq!(signer.sign_request_at(method, path, body, 1, nonce), Err(SignError::BadInput), "{method} {path}");
        }
    }

    #[test]
    fn the_demo_key_is_for_a_debug_build_running_the_demo_only() {
        assert!(wants_demo_key(true, Some("demo")));
        for backend in [None, Some(""), Some("Demo"), Some("server"), Some("demo ")] {
            assert!(!wants_demo_key(true, backend), "{backend:?}");
        }
        for backend in [None, Some("demo")] {
            assert!(!wants_demo_key(false, backend), "a release build never: {backend:?}");
        }
        // the debug-only demo signer is the published demo key (the vectors' "demo" key), never a file's
        let doc = vectors();
        assert_eq!(std::str::from_utf8(DEMO_KEY_HEX).unwrap(), doc["keys"]["demo"].as_str().unwrap());
        let demo = AppSigner::demo();
        let expected = signer_for(&doc, "demo");
        let header = demo.sign("GET", "/api/agents/health", &"0".repeat(64)).unwrap();
        let parts: Vec<&str> = header.split('.').collect();
        let again = expected.sign_request_at("GET", "/api/agents/health", &"0".repeat(64), parts[1].parse().unwrap(), parts[2]).unwrap();
        assert_eq!(header, again);
    }

    #[test]
    fn a_missing_secret_is_looked_for_again_at_most_every_ten_seconds_and_a_bad_one_never() {
        let dir = std::env::temp_dir().join(format!("mc-sign-retry-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("app-secret");
        let t0 = Instant::now();
        let signer = AppSigner::at(Ok(file.clone()));
        assert_eq!(signer.signer_at(t0).unwrap_err(), SignError::Missing);
        std::fs::write(&file, "ab".repeat(32)).unwrap(); // the collector made it
        assert_eq!(signer.signer_at(t0 + Duration::from_secs(9)).unwrap_err(), SignError::Missing, "throttled");
        assert!(signer.signer_at(t0 + Duration::from_secs(10)).is_ok(), "picked up after the throttle");
        std::fs::write(&file, "zz".repeat(32)).unwrap();
        assert!(signer.signer_at(t0 + Duration::from_secs(60)).is_ok(), "a loaded key is kept");

        let bad = AppSigner::at(Ok(file.clone())); // malformed now
        assert_eq!(bad.signer_at(t0).unwrap_err(), SignError::Malformed);
        std::fs::write(&file, "ab".repeat(32)).unwrap();
        for later in [10, 11, 3600] {
            assert_eq!(bad.signer_at(t0 + Duration::from_secs(later)).unwrap_err(), SignError::Malformed, "never retried");
        }
        let no_folder = AppSigner::at(secret_path(None));
        assert_eq!(no_folder.signer_at(t0).unwrap_err(), SignError::NoFolder);
        assert_eq!(no_folder.signer_at(t0 + Duration::from_secs(60)).unwrap_err(), SignError::NoFolder);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn signs_the_b8c_dismiss_route_and_nothing_next_to_it() {
        let doc = vectors();
        let signer = signer_for(&doc, "test");
        let body = concat!("e3b0c44298fc1c149afbf4", "c8996fb92427ae41e4649b", "934ca495991b7852b855");
        let nonce = concat!("0123456789abcdef012345", "6789abcdef");
        assert!(signer.sign_request_at("POST", "/api/agents/launch/requests/dismiss", body, 1, nonce).is_ok());
        for (method, path) in [
            ("GET", "/api/agents/launch/requests/dismiss"),
            ("POST", "/api/agents/launch/requests"),
            ("POST", "/api/agents/launch/requests/"),
            ("POST", "/api/agents/launch/requests/dismiss/"),
            ("POST", "/api/agents/launch/request"),
            ("POST", "/ingest/launch-request"), // the agents' own route: never the app's to sign
        ] {
            assert_eq!(signer.sign_request_at(method, path, body, 1, nonce), Err(SignError::BadInput), "{method} {path}");
        }
    }

    #[test]
    fn signs_the_c5b_loop_routes_and_one_run_id_segment_only() {
        let doc = vectors();
        let signer = signer_for(&doc, "test");
        let body = concat!("e3b0c44298fc1c149afbf4", "c8996fb92427ae41e4649b", "934ca495991b7852b855");
        let nonce = concat!("0123456789abcdef012345", "6789abcdef");
        let longest = format!("/api/agents/loops/a{}", "b".repeat(MAX_RUN_ID - 1));
        let longest_with_query = format!("{longest}?privacy=off");
        for (method, path) in [
            ("GET", "/api/agents/loops"),
            ("GET", "/api/agents/loops?privacy=full"),
            ("POST", "/api/agents/loops/options"),
            ("POST", "/api/agents/loops/pin"),
            ("POST", "/api/agents/loops/prepare"),
            ("POST", "/api/agents/loops/commit"),
            ("POST", "/api/agents/loops/card/prepare"),
            ("POST", "/api/agents/loops/card/commit"),
            ("POST", "/api/agents/loops/stop"),
            ("POST", "/api/agents/loops/lineage"),
            ("POST", "/api/agents/loops/timeline"),
            ("POST", "/api/agents/loops/promote/prepare"),
            ("POST", "/api/agents/loops/promote/commit"),
            ("POST", "/api/agents/loops/shadow/stop"),
            ("POST", "/api/agents/loops/next-action"),
            ("POST", "/api/agents/loops/ab/prepare"),
            ("POST", "/api/agents/loops/ab/commit"),
            ("POST", "/api/agents/loops/ab/stop"),
            ("GET", "/api/agents/loops/0a1b2c3d-0000-4000-8000-000000000001"),
            ("GET", "/api/agents/loops/0a1b2c3d-0000-4000-8000-000000000001?privacy=off"),
            ("GET", "/api/agents/loops/demo-loop.1:a_b"),
            ("GET", "/api/agents/loops/x"),
            ("GET", longest.as_str()),
            ("GET", longest_with_query.as_str()), // the 80-character id, then the query
        ] {
            assert!(signer.sign_request_at(method, path, body, 1, nonce).is_ok(), "{method} {path}");
        }
        let too_long = format!("/api/agents/loops/a{}", "b".repeat(MAX_RUN_ID));
        for (method, path) in [
            ("GET", "/api/agents/loops/"),                // an empty id
            ("GET", "/api/agents/loops/?privacy=off"),    // an empty id before the query
            ("GET", "/api/agents/loops/abc/def"),         // an extra segment
            ("GET", "/api/agents/loops/abc/"),            // a trailing slash is an extra (empty) segment
            ("GET", "/api/agents/loops//abc"),            // an empty segment first
            ("GET", "/api/agents/loops/.."),              // a parent step
            ("GET", "/api/agents/loops/a..b"),            // `..` anywhere
            ("GET", "/api/agents/loops/abc/../../wipe"),  // a climb out
            ("GET", "/api/agents/loops/a%2Fb"),           // an encoded slash
            ("GET", "/api/agents/loops/a%2fb"),
            ("GET", "/api/agents/loops/%2E%2E"),          // an encoded parent step
            ("GET", "/api/agents/loops/.abc"),            // must start with a letter or digit
            ("GET", "/api/agents/loops/-abc"),
            ("GET", "/api/agents/loops/a#b"),
            ("GET", "/api/agents/loops/a\\b"),
            ("GET", too_long.as_str()),                   // over 80 characters
            ("POST", "/api/agents/loops/0a1b2c3d-0000-4000-8000-000000000001"), // the id route is GET only
            ("GET", "/api/agents/loopsabc"),              // the prefix is the whole route up to its `/`
            ("GET", "/api/agents/loops/options/x"),
            ("POST", "/api/agents/loops"),                // the list is GET only
            ("GET", "/API/agents/loops/x"),               // routes are case-sensitive
            ("GET", "/api/agents/Loops/x"),
            ("GET", "/api/agents/loops/a b"),             // a space
            ("GET", "/api/agents/loops/a\u{e9}"),         // a non-ASCII byte
        ] {
            assert_eq!(signer.sign_request_at(method, path, body, 1, nonce), Err(SignError::BadInput), "{method} {path}");
        }
        for post in ["/api/agents/loops/card", "/api/agents/loops/options/", "/api/agents/loops/stop/"] {
            assert_eq!(signer.sign_request_at("POST", post, body, 1, nonce), Err(SignError::BadInput), "POST {post}");
        }
    }

    #[test]
    fn refuses_inputs_outside_the_agents_api() {
        let doc = vectors();
        let signer = signer_for(&doc, "test");
        let body = concat!("e3b0c44298fc1c149afbf4", "c8996fb92427ae41e4649b", "934ca495991b7852b855");
        let nonce = concat!("0123456789abcdef012345", "6789abcdef");
        assert!(signer.sign_request_at("GET", "/api/agents/live", body, 1, nonce).is_ok());
        for (method, path, hash, n) in [
            ("PUT", "/api/agents/live", body, nonce),
            ("GET", "/api/layouts", body, nonce),
            ("GET", "/api/agents/live\nX", body, nonce),
            ("GET", "/api/agents/a b", body, nonce),
            ("GET", "/api/agents/live", "abc", nonce),
            ("GET", "/api/agents/live", &body.to_uppercase(), nonce),
            ("GET", "/api/agents/live", body, "short"),
        ] {
            assert_eq!(signer.sign_request_at(method, path, hash, 1, n), Err(SignError::BadInput), "{method} {path}");
        }
        let long = format!("/api/agents/{}", "x".repeat(300));
        assert_eq!(signer.sign_request_at("GET", &long, body, 1, nonce), Err(SignError::BadInput));
    }

    #[test]
    fn a_malformed_or_missing_secret_fails_closed() {
        for bad in [&b""[..], b"abc", &[b'A'; 64], &[b'g'; 64], &[b'a'; 66], b"\n"] {
            assert_eq!(Signer::from_file_bytes(bad).unwrap_err(), SignError::Malformed);
        }
        let mut with_two_newlines = vec![b'a'; 64];
        with_two_newlines.extend_from_slice(b"\n\n");
        assert_eq!(Signer::from_file_bytes(&with_two_newlines).unwrap_err(), SignError::Malformed);
        let mut ok = vec![b'a'; 64];
        ok.push(b'\n');
        assert!(Signer::from_file_bytes(&ok).is_ok());

        let dir = std::env::temp_dir().join(format!("mc-sign-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let missing = AppSigner::at(Ok(dir.join("app-secret")));
        assert_eq!(missing.sign("GET", "/api/agents/live", &"0".repeat(64)), Err(SignError::Missing));
        assert!(!missing.verify(&"0".repeat(32), 200, &"0".repeat(64), &"0".repeat(64)));
        // a secret written right after the first call is not picked up yet (the retry is throttled to RETRY_MISSING)
        std::fs::write(dir.join("app-secret"), "ab".repeat(32)).unwrap();
        assert_eq!(missing.sign("GET", "/api/agents/live", &"0".repeat(64)), Err(SignError::Missing));
        let fresh = AppSigner::at(Ok(dir.join("app-secret")));
        let header = fresh.sign("GET", "/api/agents/live", &"0".repeat(64)).unwrap();
        assert!(header.starts_with("v1.") && header.len() == 3 + 13 + 1 + 32 + 1 + 64);
        std::fs::write(dir.join("app-secret"), "zz".repeat(32)).unwrap();
        assert_eq!(AppSigner::at(Ok(dir.join("app-secret"))).sign("GET", "/api/agents/live", &"0".repeat(64)), Err(SignError::Malformed));
        std::fs::write(dir.join("app-secret"), "a".repeat(200)).unwrap();
        assert_eq!(Signer::load(&dir.join("app-secret")).unwrap_err(), SignError::Malformed);
        // A8 review: a file holding the public demo key (with or without its newline) is refused, never signed with
        std::fs::write(dir.join("app-secret"), DEMO_KEY_HEX).unwrap();
        assert_eq!(Signer::load(&dir.join("app-secret")).unwrap_err(), SignError::Malformed);
        let mut with_newline = DEMO_KEY_HEX.to_vec();
        with_newline.push(b'\n');
        std::fs::write(dir.join("app-secret"), &with_newline).unwrap();
        assert_eq!(AppSigner::at(Ok(dir.join("app-secret"))).sign("GET", "/api/agents/live", &"0".repeat(64)), Err(SignError::Malformed));
        assert_eq!(AppSigner::at(secret_path(None)).sign("GET", "/api/agents/live", &"0".repeat(64)), Err(SignError::NoFolder));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn each_signature_has_a_fresh_nonce_and_the_debug_form_hides_the_key() {
        let a = random_nonce().unwrap();
        let b = random_nonce().unwrap();
        assert_ne!(a, b);
        assert!(is_lower_hex(&a, 32));
        let doc = vectors();
        let signer = signer_for(&doc, "test");
        let printed = format!("{signer:?}");
        assert!(!printed.contains(doc["keys"]["test"].as_str().unwrap()) && printed.contains("hidden"));
        for error in [SignError::Missing, SignError::Malformed, SignError::Unreadable, SignError::NoFolder, SignError::BadInput] {
            assert!(!error.as_str().contains('\\') && !error.as_str().contains("Users"));
        }
    }

    #[test]
    fn secret_path_is_under_localappdata() {
        let path = secret_path(Some(r"C:\Users\someone\AppData\Local")).unwrap();
        assert!(path.ends_with(Path::new("MissionControl").join("app-secret")));
        assert_eq!(secret_path(Some("")).unwrap_err(), SignError::NoFolder);
    }
}
