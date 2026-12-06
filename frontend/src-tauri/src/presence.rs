//! Stage 4 B1: the presence proof (docs/briefs/s4-b1-presence.md). This device's Windows Hello holds an RSA-2048 key
//! made for this app (`KEY_NAME`); its private half never leaves Windows (the TPM where there is one). The collector
//! keeps only the public half and checks signatures by it (`core/agents/presence.py`).
//!
//! Three commands, each off the main thread (a Hello dialog can stay open for a minute; a sync command would freeze the
//! window) and each with its own capability:
//!   * `presence_status`: is Hello set up, does this device hold the app's key, and is it the key the COLLECTOR trusts
//!     (`matches`). The collector's fingerprint comes from a signed `GET /api/agents/presence` to server.py, its answer
//!     proof checked like the webview's. `matches: false` means "the dashboard's key is not this device's Hello key".
//!   * `presence_enroll`: create the key (shows Hello), or read the existing one's public half; the webview sends it on.
//!   * `presence_sign(purpose, message_b64)`: `purpose` from a fixed list; signs `purpose \0 message` (shows Hello, every
//!     time: no unlock window). It checks `matches` FIRST and refuses on a mismatch, before any dialog; the credential
//!     is opened afresh on every call and never kept.
//!
//! The demo presence key (the browser stand-in's, public on purpose) is refused here in every build: a collector that
//! trusts it is a mismatch, before any Hello call. Errors are one of five fixed words; no OS text reaches the webview.

use sha2::{Digest, Sha256};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

/// The app's credential name in Hello (one per Windows user).
pub const KEY_NAME: &str = "MissionControl.Presence.v1";
/// What Rust will sign for. `mc-approve-v1` (dashboard approvals, 4a-2) is reserved and refused until it is built.
/// 5.2 D3 (docs/briefs/s5-2-d3-states.md, DX report (d)): a loop version's go-live, revert and shadow start, an A/B run
/// (5.2 D5: live; the collector issues its nonce at /api/agents/loops/ab/prepare) and a promotion card's decision each
/// have their own purpose, so a signature for one is never valid for another (the collector verifies
/// `purpose \0 message`).
pub const PURPOSES: [&str; 9] = [
    "mc-launch-v1", "mc-enrol-v1", "mc-remove-v1", "mc-settings-v1",
    "mc-golive-v1", "mc-revert-v1", "mc-shadow-v1", "mc-ab-v1", "mc-card-v1",
];
pub const RESERVED_PURPOSES: [&str; 1] = ["mc-approve-v1"];
/// B8a (docs/briefs/s4-b8-templates.md H2): the purposes signed over B7's hash-bound shape `id \0 nonce \0 <64 hex>`
/// only (is_launch_message): a launch, and a launch-settings change (`change_id \0 nonce \0 sha256(new settings doc)`).
/// 5.2 D3: every promotion purpose too (`prepare_id \0 nonce \0 sha256(summary)`; the prepare id is a uuid4).
pub const HASH_BOUND_PURPOSES: [&str; 7] = [
    "mc-launch-v1", "mc-settings-v1", "mc-golive-v1", "mc-revert-v1", "mc-shadow-v1", "mc-ab-v1", "mc-card-v1",
];
/// SHA-256 of the demo presence key's SPKI DER (frontend/src/security/demoPresenceKey.ts; tests/presence_vectors.json).
pub const DEMO_FINGERPRINT: &str = concat!("3d613af569529b78a9d5cd", "4bd0a27c27e104a2f545db", "efa7078c27109e67662a");
pub const MAX_MESSAGE_BYTES: usize = 1024;
pub const SIGNATURE_BYTES: usize = 256;
const MAX_SPKI_BYTES: usize = 512;
const STATUS_PATH: &str = "/api/agents/presence";
const EMPTY_SHA256: &str = concat!("e3b0c44298fc1c149afbf4", "c8996fb92427ae41e4649b", "934ca495991b7852b855");
const MAX_RESPONSE_BYTES: usize = 64 * 1024;
const HTTP_TIMEOUT: Duration = Duration::from_secs(5);

/// The five errors the webview can see.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PresenceError {
    NotSupported,
    NotEnrolled,
    Mismatch,
    Cancelled,
    Failed,
}

impl PresenceError {
    pub fn as_str(self) -> &'static str {
        match self {
            PresenceError::NotSupported => "not_supported",
            PresenceError::NotEnrolled => "not_enrolled",
            PresenceError::Mismatch => "mismatch",
            PresenceError::Cancelled => "cancelled",
            PresenceError::Failed => "failed",
        }
    }
}

/// What a Hello call can end in (the real one maps KeyCredentialStatus and every error onto these).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HelloFailure {
    NotFound,
    AlreadyExists,
    Cancelled,
    /// The credential opened for signing is not the one checked a moment before.
    Changed,
    Other,
}

pub fn map_failure(failure: HelloFailure) -> PresenceError {
    match failure {
        HelloFailure::NotFound => PresenceError::NotEnrolled,
        HelloFailure::Cancelled => PresenceError::Cancelled,
        HelloFailure::Changed => PresenceError::Mismatch,
        HelloFailure::AlreadyExists | HelloFailure::Other => PresenceError::Failed,
    }
}

pub struct Created {
    pub spki_der: Vec<u8>,
    /// Hello's attestation status as information only (B0 §4.3): Some(true) attested, Some(false) not supported.
    pub tpm_backed: Option<bool>,
}

/// Windows Hello, behind a trait: the tests use `fake::FakeHello` and never call the real one.
pub trait Hello: Send + Sync {
    fn supported(&self) -> bool;
    /// The public key (SPKI DER) of the app's credential on this device. Shows no dialog.
    fn public_key(&self) -> Result<Vec<u8>, HelloFailure>;
    /// Create the credential, failing if it exists (shows Hello).
    fn create(&self) -> Result<Created, HelloFailure>;
    /// Open the credential afresh, check its public key's fingerprint is `expected_fingerprint`, then sign `data`
    /// (shows Hello). Nothing is kept between calls.
    fn sign(&self, data: &[u8], expected_fingerprint: &str) -> Result<Vec<u8>, HelloFailure>;
}

/// The fingerprint of the key the collector trusts (None: nothing enrolled there).
pub trait CollectorKey {
    fn fingerprint(&self) -> Result<Option<String>, PresenceError>;
}

pub fn fingerprint(der: &[u8]) -> String {
    Sha256::digest(der).iter().map(|b| format!("{b:02x}")).collect()
}

fn is_fingerprint(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// The purposes Rust signs for: the fixed list, exactly (the reserved one, case variants and anything else refused).
pub fn purpose_allowed(purpose: &str) -> bool {
    PURPOSES.contains(&purpose) && !RESERVED_PURPOSES.contains(&purpose)
}

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct Status {
    pub supported: bool,
    pub enrolled_here: bool,
    pub collector_fingerprint: Option<String>,
    pub matches: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct Enrolled {
    pub public_key_spki_der_b64: String,
    pub tpm_backed: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct Signed {
    pub signature_b64: String,
}

/// The collector's fingerprint, refusing the demo key's before anything else.
fn collector_fingerprint(collector: &dyn CollectorKey) -> Result<Option<String>, PresenceError> {
    let found = collector.fingerprint()?;
    if found.as_deref() == Some(DEMO_FINGERPRINT) {
        return Err(PresenceError::Mismatch);
    }
    Ok(found)
}

pub fn status(hello: &dyn Hello, collector: &dyn CollectorKey) -> Result<Status, PresenceError> {
    let collector_fp = collector_fingerprint(collector)?;
    if !hello.supported() {
        return Ok(Status { supported: false, enrolled_here: false, collector_fingerprint: collector_fp, matches: false });
    }
    let here = match hello.public_key() {
        Ok(der) => Some(fingerprint(&der)),
        Err(HelloFailure::NotFound) => None,
        Err(failure) => return Err(map_failure(failure)),
    };
    let matches = matches!((&here, &collector_fp), (Some(a), Some(b)) if a == b);
    Ok(Status { supported: true, enrolled_here: here.is_some(), collector_fingerprint: collector_fp, matches })
}

pub fn enroll(hello: &dyn Hello) -> Result<Enrolled, PresenceError> {
    if !hello.supported() {
        return Err(PresenceError::NotSupported);
    }
    let created = match hello.create() {
        Ok(created) => created,
        // the key exists on this device already (say, after a removal): its public half, no dialog needed for that
        Err(HelloFailure::AlreadyExists) => Created { spki_der: hello.public_key().map_err(map_failure)?, tpm_backed: None },
        Err(failure) => return Err(map_failure(failure)),
    };
    if created.spki_der.is_empty() || created.spki_der.len() > MAX_SPKI_BYTES || fingerprint(&created.spki_der) == DEMO_FINGERPRINT {
        return Err(PresenceError::Failed);
    }
    Ok(Enrolled { public_key_spki_der_b64: b64_encode(&created.spki_der), tpm_backed: created.tpm_backed })
}

pub fn sign(hello: &dyn Hello, collector: &dyn CollectorKey, purpose: &str, message_b64: &str) -> Result<Signed, PresenceError> {
    if !purpose_allowed(purpose) {
        return Err(PresenceError::Failed);
    }
    let message = b64_decode(message_b64).filter(|m| m.len() <= MAX_MESSAGE_BYTES).ok_or(PresenceError::Failed)?;
    // Second review item 3: a launch signature is only ever over B7's exact shape (before the backend or any dialog).
    if HASH_BOUND_PURPOSES.contains(&purpose) && !is_launch_message(&message) {
        return Err(PresenceError::Failed);
    }
    // Second review item 1: an enrolment signature is over `nonce \0 <THIS device's key>` only (checked below), and the
    // collector checks it with its last ACCEPTED key, not its key file's: so it is signed even when the collector's key
    // file holds another key (re-confirming after a swap). Launch and removal signatures need the collector's key to
    // be this device's key, checked before any dialog.
    let collector_fp = if purpose == "mc-enrol-v1" { None } else { Some(collector_fingerprint(collector)?) };
    if !hello.supported() {
        return Err(PresenceError::NotSupported);
    }
    let here = fingerprint(&hello.public_key().map_err(map_failure)?);
    if collector_fp.is_some_and(|fp| fp.as_deref() != Some(here.as_str())) {
        return Err(PresenceError::Mismatch); // before any dialog
    }
    // Review P-a: Hello shows no text, so the webview can't be trusted to word what is signed. An enrolment or removal
    // signature is only ever over `nonce \0 <this device's key fingerprint>`; anything else for those purposes is refused.
    if !HASH_BOUND_PURPOSES.contains(&purpose) && !is_key_message(&message, &here) {
        return Err(PresenceError::Failed);
    }
    let mut data = Vec::with_capacity(purpose.len() + 1 + message.len());
    data.extend_from_slice(purpose.as_bytes());
    data.push(0);
    data.extend_from_slice(&message);
    let signature = hello.sign(&data, &here).map_err(map_failure)?;
    if signature.len() != SIGNATURE_BYTES {
        return Err(PresenceError::Failed);
    }
    Ok(Signed { signature_b64: b64_encode(&signature) })
}

fn is_lower_hex(bytes: &[u8]) -> bool {
    bytes.iter().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(b))
}

/// `nonce \0 fingerprint`: a 32-lowercase-hex challenge and exactly this key's fingerprint.
fn is_key_message(message: &[u8], fingerprint: &str) -> bool {
    message.len() == 32 + 1 + 64 && is_lower_hex(&message[..32]) && message[32] == 0 && &message[33..] == fingerprint.as_bytes()
}

/// B7's mc-launch-v1 message (docs/briefs/s4-b7-launcher.md, `/launch/commit`), exactly:
/// `launch_id \0 nonce \0 hex(sha256(summary))`, with `launch_id` a lowercase hyphenated uuid (8-4-4-4-12, as Python's
/// `str(uuid.uuid4())` spells it), `nonce` 32 lowercase hex (a B1 challenge) and the hash 64 lowercase hex. Strict on
/// purpose: Hello shows no text, so nothing else can be signed for a launch (the native summary UI is out of scope).
pub fn is_launch_message(message: &[u8]) -> bool {
    const LEN: usize = 36 + 1 + 32 + 1 + 64;
    if message.len() != LEN || message[36] != 0 || message[69] != 0 {
        return false;
    }
    let id = &message[..36];
    let uuid = [0..8, 9..13, 14..18, 19..23, 24..36].iter().all(|r| is_lower_hex(&id[r.clone()]))
        && [8, 13, 18, 23].iter().all(|&i| id[i] == b'-');
    uuid && is_lower_hex(&message[37..69]) && is_lower_hex(&message[70..])
}

/// Second review item 2: one Hello request at a time (create or sign). A second call while one is in flight gets
/// `failed` at once, so two dialogs never race for the front and the dialog finder below can't confuse them.
pub struct Gate(std::sync::atomic::AtomicBool);

impl Gate {
    pub const fn new() -> Gate {
        Gate(std::sync::atomic::AtomicBool::new(false))
    }
    pub fn run<T>(&self, call: impl FnOnce() -> Result<T, PresenceError>) -> Result<T, PresenceError> {
        use std::sync::atomic::Ordering;
        if self.0.compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst).is_err() {
            return Err(PresenceError::Failed);
        }
        struct Release<'a>(&'a std::sync::atomic::AtomicBool);
        impl Drop for Release<'_> {
            fn drop(&mut self) {
                self.0.store(false, std::sync::atomic::Ordering::SeqCst);
            }
        }
        let _release = Release(&self.0); // released on every way out, a panic included
        call()
    }
}

/// The app's one gate for `presence_enroll` and `presence_sign`.
pub static HELLO_GATE: Gate = Gate::new();

/// Second review item 2: the Hello dialog to bring forward is one that appeared AFTER this request started: of the
/// dialog windows now (`now`), those not in the snapshot taken before (`before`). Exactly one such window, or none
/// (zero: not up yet; two or more: can't tell which is ours, so none is touched).
pub fn the_new_dialog(before: &[usize], now: &[usize]) -> Option<usize> {
    let mut fresh = now.iter().copied().filter(|w| *w != 0 && !before.contains(w));
    match (fresh.next(), fresh.next()) {
        (Some(only), None) => Some(only),
        _ => None,
    }
}

// --- base64 (standard alphabet, padded; decoding is canonical only) --------------------------------------------------------
const B64: &[u8] = concat!("ABCDEFGHIJKLMNOPQRSTUV", "WXYZabcdefghijklmnopqr", "stuvwxyz0123456789+/").as_bytes();
const _: () = assert!(B64.len() == 64);

pub fn b64_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let n = (u32::from(chunk[0]) << 16) | (u32::from(*chunk.get(1).unwrap_or(&0)) << 8) | u32::from(*chunk.get(2).unwrap_or(&0));
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(B64[((n >> (18 - 6 * i)) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// None for anything that is not the canonical encoding of some bytes (so one value has exactly one spelling).
pub fn b64_decode(text: &str) -> Option<Vec<u8>> {
    let raw = text.as_bytes();
    if raw.len() % 4 != 0 || raw.len() > 4 * (MAX_MESSAGE_BYTES + 2) {
        return None;
    }
    let mut out = Vec::with_capacity(raw.len() / 4 * 3);
    for (index, chunk) in raw.chunks(4).enumerate() {
        let last = index == raw.len() / 4 - 1;
        let pad = chunk.iter().rev().take_while(|&&c| c == b'=').count();
        if pad > 2 || (pad > 0 && !last) {
            return None;
        }
        let mut n = 0u32;
        for &c in &chunk[..4 - pad] {
            n = (n << 6) | B64.iter().position(|&b| b == c)? as u32;
        }
        n <<= 6 * pad as u32;
        let bytes = [(n >> 16) as u8, (n >> 8) as u8, n as u8];
        out.extend_from_slice(&bytes[..3 - pad]);
    }
    (b64_encode(&out) == text).then_some(out)
}

// --- the collector's fingerprint, through server.py ------------------------------------------------------------------------
pub struct Response {
    pub status: u16,
    pub proof: Option<String>,
    pub body: Vec<u8>,
}

/// A whole `Connection: close` HTTP/1.1 response: the status, the `X-MC-Auth-Response` header and the body. None for a
/// chunked body, a Content-Length that disagrees, or anything malformed (fail closed).
pub fn parse_response(raw: &[u8]) -> Option<Response> {
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n")?;
    let head = std::str::from_utf8(&raw[..split]).ok()?;
    let body = raw[split + 4..].to_vec();
    let mut lines = head.split("\r\n");
    let status_line = lines.next()?;
    let mut parts = status_line.splitn(3, ' ');
    let version = parts.next()?;
    if version != "HTTP/1.1" && version != "HTTP/1.0" {
        return None;
    }
    let code = parts.next()?;
    if code.len() != 3 || !code.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let status: u16 = code.parse().ok()?;
    let mut proof = None;
    let mut length = None;
    for line in lines {
        let (name, value) = line.split_once(':')?;
        let (name, value) = (name.trim().to_ascii_lowercase(), value.trim());
        match name.as_str() {
            "transfer-encoding" => return None,
            "content-length" => {
                if length.replace(value.parse::<usize>().ok()?).is_some() {
                    return None;
                }
            }
            "x-mc-auth-response" => {
                if proof.replace(value.to_string()).is_some() {
                    return None;
                }
            }
            _ => {}
        }
    }
    if length.is_some_and(|n| n != body.len()) {
        return None;
    }
    Some(Response { status, proof, body })
}

/// The port of a `http://127.0.0.1:<port>` base (the Supervisor's), or None.
pub fn loopback_port(base: &str) -> Option<u16> {
    let port = base.strip_prefix("http://127.0.0.1:")?;
    if port.is_empty() || port.len() > 5 || !port.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    port.parse().ok().filter(|&p| p != 0)
}

/// What the signed GET needs from the app's signer (the AppSigner; a fake in the tests).
pub trait RequestSigner {
    fn sign(&self, method: &str, path: &str, body_sha256_hex: &str) -> Option<String>;
    fn verify(&self, nonce: &str, status: u16, body_sha256_hex: &str, proof: &str) -> bool;
}

impl RequestSigner for crate::signing::AppSigner {
    fn sign(&self, method: &str, path: &str, body_sha256_hex: &str) -> Option<String> {
        crate::signing::AppSigner::sign(self, method, path, body_sha256_hex).ok()
    }
    fn verify(&self, nonce: &str, status: u16, body_sha256_hex: &str, proof: &str) -> bool {
        crate::signing::AppSigner::verify(self, nonce, status, body_sha256_hex, proof)
    }
}

/// The collector's key fingerprint from server.py's `GET /api/agents/presence`, signed and its answer proof checked.
pub struct ServerKey<'a> {
    pub port: u16,
    pub signer: &'a dyn RequestSigner,
}

impl CollectorKey for ServerKey<'_> {
    fn fingerprint(&self) -> Result<Option<String>, PresenceError> {
        let header = self.signer.sign("GET", STATUS_PATH, EMPTY_SHA256).ok_or(PresenceError::Failed)?;
        let nonce = header.split('.').nth(2).filter(|n| n.len() == 32).ok_or(PresenceError::Failed)?.to_string();
        let raw = http_get(self.port, STATUS_PATH, &header).ok_or(PresenceError::Failed)?;
        fingerprint_from(&raw, &nonce, self.signer)
    }
}

/// The fingerprint in a verified 200 answer: `null` (nothing enrolled) or 64 lowercase hex; anything else fails.
pub fn fingerprint_from(raw: &[u8], nonce: &str, signer: &dyn RequestSigner) -> Result<Option<String>, PresenceError> {
    let response = parse_response(raw).ok_or(PresenceError::Failed)?;
    let body_hash = fingerprint(&response.body); // (the same hex sha256)
    let proof = response.proof.as_deref().ok_or(PresenceError::Failed)?;
    if response.status != 200 || !signer.verify(nonce, response.status, &body_hash, proof) {
        return Err(PresenceError::Failed);
    }
    let doc: serde_json::Value = serde_json::from_slice(&response.body).map_err(|_| PresenceError::Failed)?;
    match doc.get("fingerprint") {
        Some(serde_json::Value::Null) => Ok(None),
        Some(serde_json::Value::String(fp)) if is_fingerprint(fp) => Ok(Some(fp.clone())),
        _ => Err(PresenceError::Failed),
    }
}

fn http_get(port: u16, path: &str, auth: &str) -> Option<Vec<u8>> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500)).ok()?;
    stream.set_read_timeout(Some(HTTP_TIMEOUT)).ok()?;
    stream.set_write_timeout(Some(HTTP_TIMEOUT)).ok()?;
    let request = format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAccept: application/json\r\nX-MC-Auth: {auth}\r\n\r\n");
    stream.write_all(request.as_bytes()).ok()?;
    let mut raw = Vec::new();
    let mut buf = [0u8; 4096];
    loop {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&buf[..n]);
                if raw.len() > MAX_RESPONSE_BYTES {
                    return None;
                }
            }
            Err(_) => return None,
        }
    }
    Some(raw)
}

// --- the real Hello (Windows only; never called by a test) -----------------------------------------------------------------
#[cfg(windows)]
pub struct WindowsHello;

#[cfg(windows)]
mod win {
    use super::{Created, HelloFailure, KEY_NAME};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::Duration;
    use windows::core::{Array, HSTRING};
    use windows::Security::Credentials::{KeyCredential, KeyCredentialAttestationStatus, KeyCredentialCreationOption, KeyCredentialManager, KeyCredentialStatus};
    use windows::Security::Cryptography::Core::CryptographicPublicKeyBlobType;
    use windows::Security::Cryptography::CryptographicBuffer;
    use windows::Storage::Streams::IBuffer;

    const DIALOG_CLASS: &str = "Credential Dialog Xaml Host";
    const POLL: Duration = Duration::from_millis(100);
    const POLLS: u32 = 40; // about 4 s (B0 §4.1, Chromium's workaround)

    fn status_failure(status: KeyCredentialStatus) -> HelloFailure {
        match status {
            KeyCredentialStatus::NotFound => HelloFailure::NotFound,
            KeyCredentialStatus::UserCanceled | KeyCredentialStatus::UserPrefersPassword => HelloFailure::Cancelled,
            KeyCredentialStatus::CredentialAlreadyExists => HelloFailure::AlreadyExists,
            _ => HelloFailure::Other,
        }
    }

    fn bytes(buffer: &IBuffer) -> Result<Vec<u8>, HelloFailure> {
        let mut array = Array::<u8>::new();
        CryptographicBuffer::CopyToByteArray(buffer, &mut array).map_err(|_| HelloFailure::Other)?;
        Ok(array.to_vec())
    }

    fn open() -> Result<KeyCredential, HelloFailure> {
        let result = KeyCredentialManager::OpenAsync(&HSTRING::from(KEY_NAME)).and_then(|op| op.join()).map_err(|_| HelloFailure::Other)?;
        match result.Status().map_err(|_| HelloFailure::Other)? {
            KeyCredentialStatus::Success => result.Credential().map_err(|_| HelloFailure::Other),
            other => Err(status_failure(other)),
        }
    }

    fn public_key_of(credential: &KeyCredential) -> Result<Vec<u8>, HelloFailure> {
        let buffer = credential
            .RetrievePublicKeyWithBlobType(CryptographicPublicKeyBlobType::X509SubjectPublicKeyInfo)
            .map_err(|_| HelloFailure::Other)?;
        bytes(&buffer)
    }

    /// Every top-level window of the Hello dialog's class now, as plain numbers (FindWindowExW, child-after walk).
    fn dialog_windows() -> Vec<usize> {
        use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowExW;
        let class: Vec<u16> = DIALOG_CLASS.encode_utf16().chain(std::iter::once(0)).collect();
        let mut found = Vec::new();
        let mut after: windows_sys::Win32::Foundation::HWND = std::ptr::null_mut();
        for _ in 0..64 {
            // SAFETY: `class` is a NUL-terminated UTF-16 string that outlives the call; null parent = top-level windows,
            // `after` is null or a handle this walk just returned; a null window name is allowed.
            let window = unsafe { FindWindowExW(std::ptr::null_mut(), after, class.as_ptr(), std::ptr::null()) };
            if window.is_null() {
                break;
            }
            found.push(window as usize);
            after = window;
        }
        found
    }

    /// The Hello dialog of a desktop app can open behind its window (a Windows bug): bring it to the front, polling for a
    /// bounded time. Second review item 2: only a dialog that appeared after this request started (`before` is the
    /// snapshot taken first), and only when exactly one did, so another process's Hello dialog is never raised. Stops
    /// at the first success or when `done`.
    fn bring_dialog_forward(before: Vec<usize>, done: Arc<AtomicBool>) -> std::thread::JoinHandle<()> {
        std::thread::spawn(move || {
            use windows_sys::Win32::UI::WindowsAndMessaging::SetForegroundWindow;
            for _ in 0..POLLS {
                if done.load(Ordering::SeqCst) {
                    return;
                }
                if let Some(window) = super::the_new_dialog(&before, &dialog_windows()) {
                    // SAFETY: `window` is a handle FindWindowExW just returned; a stale handle only makes the call fail.
                    // Keep polling until the dialog really came forward (review R6).
                    if unsafe { SetForegroundWindow(window as windows_sys::Win32::Foundation::HWND) } != 0 {
                        return;
                    }
                }
                std::thread::sleep(POLL);
            }
        })
    }

    fn with_dialog<T>(call: impl FnOnce() -> T) -> T {
        let done = Arc::new(AtomicBool::new(false));
        let poller = bring_dialog_forward(dialog_windows(), done.clone()); // the snapshot BEFORE the request starts
        let out = call();
        done.store(true, Ordering::SeqCst);
        let _ = poller.join();
        out
    }

    impl super::Hello for super::WindowsHello {
        fn supported(&self) -> bool {
            KeyCredentialManager::IsSupportedAsync().and_then(|op| op.join()).unwrap_or(false)
        }

        fn public_key(&self) -> Result<Vec<u8>, HelloFailure> {
            public_key_of(&open()?)
        }

        fn create(&self) -> Result<Created, HelloFailure> {
            let result = with_dialog(|| {
                KeyCredentialManager::RequestCreateAsync(&HSTRING::from(KEY_NAME), KeyCredentialCreationOption::FailIfExists).and_then(|op| op.join())
            })
            .map_err(|_| HelloFailure::Other)?;
            match result.Status().map_err(|_| HelloFailure::Other)? {
                KeyCredentialStatus::Success => {}
                other => return Err(status_failure(other)),
            }
            let credential = result.Credential().map_err(|_| HelloFailure::Other)?;
            let spki_der = public_key_of(&credential)?;
            // information only (B0 §4.3): the chain is never parsed
            let tpm_backed = match credential.GetAttestationAsync().and_then(|op| op.join()).and_then(|r| r.Status()) {
                Ok(KeyCredentialAttestationStatus::Success) => Some(true),
                Ok(KeyCredentialAttestationStatus::NotSupported) => Some(false),
                _ => None,
            };
            Ok(Created { spki_der, tpm_backed })
        }

        fn sign(&self, data: &[u8], expected_fingerprint: &str) -> Result<Vec<u8>, HelloFailure> {
            let credential = open()?; // afresh: never cached
            if super::fingerprint(&public_key_of(&credential)?) != expected_fingerprint {
                return Err(HelloFailure::Changed);
            }
            let buffer = CryptographicBuffer::CreateFromByteArray(data).map_err(|_| HelloFailure::Other)?;
            let result = with_dialog(|| credential.RequestSignAsync(&buffer).and_then(|op| op.join())).map_err(|_| HelloFailure::Other)?;
            match result.Status().map_err(|_| HelloFailure::Other)? {
                KeyCredentialStatus::Success => bytes(&result.Result().map_err(|_| HelloFailure::Other)?),
                other => Err(status_failure(other)),
            }
        }
    }
}

/// Elsewhere than Windows there is no Hello: unsupported.
#[cfg(not(windows))]
pub struct WindowsHello;

#[cfg(not(windows))]
impl Hello for WindowsHello {
    fn supported(&self) -> bool {
        false
    }
    fn public_key(&self) -> Result<Vec<u8>, HelloFailure> {
        Err(HelloFailure::Other)
    }
    fn create(&self) -> Result<Created, HelloFailure> {
        Err(HelloFailure::Other)
    }
    fn sign(&self, _data: &[u8], _expected_fingerprint: &str) -> Result<Vec<u8>, HelloFailure> {
        Err(HelloFailure::Other)
    }
}

#[cfg(test)]
pub(crate) mod fake {
    use super::*;
    use std::sync::Mutex;

    /// A Hello that records every call. `key` None: nothing enrolled here. Signatures are a fixed 256-byte pattern over
    /// the data's hash (the collector's verifier is Python's to test; here only what reaches Hello matters).
    pub struct FakeHello {
        pub supported: bool,
        pub key: Mutex<Option<Vec<u8>>>,
        pub create_result: Result<Vec<u8>, HelloFailure>,
        pub sign_result: Option<HelloFailure>,
        pub calls: Mutex<Vec<String>>,
        pub signed: Mutex<Vec<Vec<u8>>>,
    }

    impl FakeHello {
        pub fn new(key: Option<&[u8]>) -> FakeHello {
            FakeHello {
                supported: true,
                key: Mutex::new(key.map(<[u8]>::to_vec)),
                create_result: Ok(b"new-key".to_vec()),
                sign_result: None,
                calls: Mutex::new(Vec::new()),
                signed: Mutex::new(Vec::new()),
            }
        }
        pub fn calls(&self) -> Vec<String> {
            self.calls.lock().unwrap().clone()
        }
        fn note(&self, what: &str) {
            self.calls.lock().unwrap().push(what.to_string());
        }
    }

    impl Hello for FakeHello {
        fn supported(&self) -> bool {
            self.note("supported");
            self.supported
        }
        fn public_key(&self) -> Result<Vec<u8>, HelloFailure> {
            self.note("public_key");
            self.key.lock().unwrap().clone().ok_or(HelloFailure::NotFound)
        }
        fn create(&self) -> Result<Created, HelloFailure> {
            self.note("create");
            let mut key = self.key.lock().unwrap();
            if key.is_some() {
                return Err(HelloFailure::AlreadyExists);
            }
            let der = self.create_result.clone()?;
            *key = Some(der.clone());
            Ok(Created { spki_der: der, tpm_backed: Some(true) })
        }
        fn sign(&self, data: &[u8], expected_fingerprint: &str) -> Result<Vec<u8>, HelloFailure> {
            self.note("sign");
            if let Some(failure) = self.sign_result {
                return Err(failure);
            }
            let key = self.key.lock().unwrap().clone().ok_or(HelloFailure::NotFound)?;
            if fingerprint(&key) != expected_fingerprint {
                return Err(HelloFailure::Changed);
            }
            self.signed.lock().unwrap().push(data.to_vec());
            Ok(Sha256::digest(data).iter().cycle().take(SIGNATURE_BYTES).copied().collect())
        }
    }

    pub struct FakeCollector(pub Result<Option<String>, PresenceError>);

    impl CollectorKey for FakeCollector {
        fn fingerprint(&self) -> Result<Option<String>, PresenceError> {
            self.0.clone()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::fake::{FakeCollector, FakeHello};
    use super::*;

    const KEY: &[u8] = b"a device key (the fake's SPKI)";

    fn collector_with(key: &[u8]) -> FakeCollector {
        FakeCollector(Ok(Some(fingerprint(key))))
    }

    const LAUNCH_ID: &str = "0a1b2c3d-0000-4000-8000-000000000001";
    const NONCE: &str = concat!("0123456789abcdef012345", "6789abcdef");

    /// B7's launch message, base64: `launch_id \0 nonce \0 hex(sha256(summary))`.
    fn launch() -> String {
        b64_encode(launch_text(LAUNCH_ID, NONCE, &"ab".repeat(32)).as_bytes())
    }

    fn launch_text(id: &str, nonce: &str, hash: &str) -> String {
        format!("{id}\0{nonce}\0{hash}")
    }

    #[test]
    fn the_demo_fingerprint_is_the_python_and_typescript_one() {
        let vectors: serde_json::Value = serde_json::from_str(include_str!("../../../tests/presence_vectors.json")).unwrap();
        let der = b64_decode(vectors["demo"]["spki_der_b64"].as_str().unwrap()).unwrap();
        assert_eq!(fingerprint(&der), DEMO_FINGERPRINT);
        assert_eq!(vectors["demo"]["fingerprint"], DEMO_FINGERPRINT);
    }

    #[test]
    fn only_the_listed_purposes_are_signed() {
        for purpose in PURPOSES {
            assert!(purpose_allowed(purpose), "{purpose}");
        }
        for purpose in ["mc-approve-v1", "", "mc-launch-v2", "MC-LAUNCH-V1", "mc-launch-v1\0", " mc-launch-v1", "mc-launch",
                        "mc-golive-v2", "mc-card", "MC-CARD-V1", "mc-revert-v1 ", "mc-shadow", "mc-ab-v2"] {
            assert!(!purpose_allowed(purpose), "{purpose:?}");
            let hello = FakeHello::new(Some(KEY));
            assert_eq!(sign(&hello, &collector_with(KEY), purpose, "bQ==").unwrap_err(), PresenceError::Failed);
            assert!(hello.calls().is_empty(), "refused before Hello: {purpose:?}");
        }
        assert_eq!(RESERVED_PURPOSES, ["mc-approve-v1"]);
    }

    #[test]
    fn a_signature_is_over_the_purpose_a_nul_and_the_message() {
        let hello = FakeHello::new(Some(KEY));
        let out = sign(&hello, &collector_with(KEY), "mc-launch-v1", &launch()).unwrap();
        let expected = format!("mc-launch-v1\0{}", launch_text(LAUNCH_ID, NONCE, &"ab".repeat(32)));
        assert_eq!(hello.signed.lock().unwrap().as_slice(), [expected.into_bytes()]);
        assert_eq!(b64_decode(&out.signature_b64).unwrap().len(), SIGNATURE_BYTES);
        assert_eq!(hello.calls(), ["supported", "public_key", "sign"]);
    }

    #[test]
    fn enrolment_and_removal_signatures_are_only_over_a_nonce_and_this_key() {
        let fp = fingerprint(KEY);
        let nonce = concat!("0123456789abcdef012345", "6789abcdef");
        for purpose in ["mc-enrol-v1", "mc-remove-v1"] {
            let hello = FakeHello::new(Some(KEY));
            let good = format!("{nonce}\0{fp}");
            assert!(sign(&hello, &collector_with(KEY), purpose, &b64_encode(good.as_bytes())).is_ok(), "{purpose}");
            for bad in [
                format!("{nonce}\0{}", "e".repeat(64)),           // another key
                format!("{}\0{fp}", nonce.to_uppercase()),        // not lowercase hex
                format!("{nonce}\0{fp}\0x"),                      // more fields
                format!("{nonce}x{fp}"),                          // no NUL
                "0a1b2c3d-0000-4000-8000-000000000001".to_string(), // a launch-shaped message
            ] {
                let hello = FakeHello::new(Some(KEY));
                assert_eq!(sign(&hello, &collector_with(KEY), purpose, &b64_encode(bad.as_bytes())).unwrap_err(), PresenceError::Failed, "{purpose} {bad:?}");
                assert!(!hello.calls().contains(&"sign".to_string()), "no dialog");
            }
        }
    }

    #[test]
    fn a_mismatch_is_refused_before_any_dialog() {
        for collector in [collector_with(b"another key"), FakeCollector(Ok(None))] {
            let hello = FakeHello::new(Some(KEY));
            assert_eq!(sign(&hello, &collector, "mc-launch-v1", &launch()).unwrap_err(), PresenceError::Mismatch);
            assert!(!hello.calls().contains(&"sign".to_string()), "no Hello dialog on a mismatch");
            assert!(hello.signed.lock().unwrap().is_empty());
        }
    }

    #[test]
    fn a_credential_swapped_between_the_check_and_the_signature_is_a_mismatch() {
        struct Swapping(FakeHello);
        impl Hello for Swapping {
            fn supported(&self) -> bool {
                true
            }
            fn public_key(&self) -> Result<Vec<u8>, HelloFailure> {
                let key = self.0.public_key();
                *self.0.key.lock().unwrap() = Some(b"swapped".to_vec());
                key
            }
            fn create(&self) -> Result<Created, HelloFailure> {
                self.0.create()
            }
            fn sign(&self, data: &[u8], expected: &str) -> Result<Vec<u8>, HelloFailure> {
                self.0.sign(data, expected)
            }
        }
        let hello = Swapping(FakeHello::new(Some(KEY)));
        assert_eq!(sign(&hello, &collector_with(KEY), "mc-launch-v1", &launch()).unwrap_err(), PresenceError::Mismatch);
        assert!(hello.0.signed.lock().unwrap().is_empty());
    }

    #[test]
    fn the_demo_key_is_refused_before_any_hello_call_in_every_build() {
        let demo = FakeCollector(Ok(Some(DEMO_FINGERPRINT.to_string())));
        let hello = FakeHello::new(Some(KEY));
        assert_eq!(status(&hello, &demo).unwrap_err(), PresenceError::Mismatch);
        assert_eq!(sign(&hello, &demo, "mc-launch-v1", &launch()).unwrap_err(), PresenceError::Mismatch);
        assert!(hello.calls().is_empty(), "no Hello call at all");
    }

    #[test]
    fn status_reports_each_state() {
        let collector = collector_with(KEY);
        let here = FakeHello::new(Some(KEY));
        let expected = Status { supported: true, enrolled_here: true, collector_fingerprint: Some(fingerprint(KEY)), matches: true };
        assert_eq!(status(&here, &collector).unwrap(), expected);
        let other = status(&here, &collector_with(b"other")).unwrap();
        assert!(other.enrolled_here && !other.matches);
        let nothing_there = status(&here, &FakeCollector(Ok(None))).unwrap();
        assert!(nothing_there.enrolled_here && !nothing_there.matches && nothing_there.collector_fingerprint.is_none());
        let none_here = status(&FakeHello::new(None), &collector).unwrap();
        assert!(!none_here.enrolled_here && !none_here.matches);
        let mut unsupported = FakeHello::new(Some(KEY));
        unsupported.supported = false;
        let s = status(&unsupported, &collector).unwrap();
        assert!(!s.supported && !s.enrolled_here && !s.matches);
        assert_eq!(unsupported.calls(), ["supported"]);
        assert_eq!(status(&here, &FakeCollector(Err(PresenceError::Failed))).unwrap_err(), PresenceError::Failed);
        assert!(!here.calls().contains(&"sign".to_string()) && !here.calls().contains(&"create".to_string()), "status never shows Hello");
    }

    #[test]
    fn errors_map_to_the_five_words() {
        assert_eq!(map_failure(HelloFailure::NotFound), PresenceError::NotEnrolled);
        assert_eq!(map_failure(HelloFailure::Cancelled), PresenceError::Cancelled);
        assert_eq!(map_failure(HelloFailure::Changed), PresenceError::Mismatch);
        assert_eq!(map_failure(HelloFailure::AlreadyExists), PresenceError::Failed);
        assert_eq!(map_failure(HelloFailure::Other), PresenceError::Failed);
        let words: Vec<_> = [PresenceError::NotSupported, PresenceError::NotEnrolled, PresenceError::Mismatch, PresenceError::Cancelled, PresenceError::Failed]
            .iter()
            .map(|e| e.as_str())
            .collect();
        assert_eq!(words, ["not_supported", "not_enrolled", "mismatch", "cancelled", "failed"]);
        let mut cancelled = FakeHello::new(Some(KEY));
        cancelled.sign_result = Some(HelloFailure::Cancelled);
        assert_eq!(sign(&cancelled, &collector_with(KEY), "mc-launch-v1", &launch()).unwrap_err(), PresenceError::Cancelled);
        assert_eq!(sign(&FakeHello::new(None), &collector_with(KEY), "mc-launch-v1", &launch()).unwrap_err(), PresenceError::NotEnrolled);
        let mut unsupported = FakeHello::new(Some(KEY));
        unsupported.supported = false;
        assert_eq!(sign(&unsupported, &collector_with(KEY), "mc-launch-v1", &launch()).unwrap_err(), PresenceError::NotSupported);
        assert_eq!(enroll(&unsupported).unwrap_err(), PresenceError::NotSupported);
    }

    #[test]
    fn enrolment_creates_the_key_or_reads_the_existing_one() {
        let fresh = FakeHello::new(None);
        let out = enroll(&fresh).unwrap();
        assert_eq!(out, Enrolled { public_key_spki_der_b64: b64_encode(b"new-key"), tpm_backed: Some(true) });
        assert_eq!(fresh.calls(), ["supported", "create"]);
        let existing = FakeHello::new(Some(KEY));
        assert_eq!(enroll(&existing).unwrap(), Enrolled { public_key_spki_der_b64: b64_encode(KEY), tpm_backed: None });
        let mut cancelled = FakeHello::new(None);
        cancelled.create_result = Err(HelloFailure::Cancelled);
        assert_eq!(enroll(&cancelled).unwrap_err(), PresenceError::Cancelled);
        let mut empty = FakeHello::new(None);
        empty.create_result = Ok(Vec::new());
        assert_eq!(enroll(&empty).unwrap_err(), PresenceError::Failed);
    }

    #[test]
    fn messages_must_be_canonical_base64_and_bounded() {
        let hello = FakeHello::new(Some(KEY));
        for bad in ["bQ", "bQ===", "bR==", "b Q=", "bQ==\n", "-_8=", "====", "bQ==bQ=="] {
            assert_eq!(sign(&hello, &collector_with(KEY), "mc-launch-v1", bad).unwrap_err(), PresenceError::Failed, "{bad:?}");
        }
        let too_long = b64_encode(&vec![b'a'; MAX_MESSAGE_BYTES + 1]);
        for purpose in PURPOSES {
            assert_eq!(sign(&hello, &collector_with(KEY), purpose, &too_long).unwrap_err(), PresenceError::Failed);
        }
        assert!(hello.calls().is_empty());
    }

    #[test]
    fn the_d3_purposes_are_hash_bound_and_signed_over_their_own_prefix() {
        // 5.2 D3: each new purpose signs only B7's exact shape, under its own prefix (no cross-purpose replay)
        let promotions = ["mc-golive-v1", "mc-revert-v1", "mc-shadow-v1", "mc-ab-v1", "mc-card-v1"];
        let mut signed = Vec::new();
        for purpose in promotions {
            assert!(PURPOSES.contains(&purpose) && HASH_BOUND_PURPOSES.contains(&purpose), "{purpose}");
            let hello = FakeHello::new(Some(KEY));
            let out = sign(&hello, &collector_with(KEY), purpose, &launch()).unwrap();
            let expected = format!("{purpose}\0{}", launch_text(LAUNCH_ID, NONCE, &"ab".repeat(32)));
            assert_eq!(hello.signed.lock().unwrap().as_slice(), [expected.clone().into_bytes()], "{purpose}");
            assert_eq!(hello.calls(), ["supported", "public_key", "sign"]);
            signed.push(expected);
            assert_eq!(b64_decode(&out.signature_b64).unwrap().len(), SIGNATURE_BYTES);
            // a launch-shaped message that is not B7's exact shape is refused for them too
            let bad = b64_encode(format!("{}\0x", launch_text(LAUNCH_ID, NONCE, &"ab".repeat(32))).as_bytes());
            let other = FakeHello::new(Some(KEY));
            assert_eq!(sign(&other, &collector_with(KEY), purpose, &bad).unwrap_err(), PresenceError::Failed);
            assert!(other.calls().is_empty(), "refused before Hello: {purpose}");
            // the enrolment's key-bound shape is never signed for them
            let key_message = b64_encode(format!("{NONCE}\0{}", fingerprint(KEY)).as_bytes());
            let refused = FakeHello::new(Some(KEY));
            assert_eq!(sign(&refused, &collector_with(KEY), purpose, &key_message).unwrap_err(), PresenceError::Failed);
            assert!(refused.calls().is_empty(), "refused before Hello: {purpose}");
        }
        signed.sort();
        signed.dedup();
        assert_eq!(signed.len(), promotions.len(), "every purpose signs different bytes");
        assert_eq!(PURPOSES.len(), 9);
        assert_eq!(HASH_BOUND_PURPOSES.len(), 7);
    }

    #[test]
    fn a_launch_signature_is_only_over_b7_s_exact_message() {
        assert!(is_launch_message(launch_text(LAUNCH_ID, NONCE, &"0f".repeat(32)).as_bytes()));
        let hash = "ab".repeat(32);
        let bad = [
            launch_text(NONCE, LAUNCH_ID, &hash),                                  // nonce and launch id swapped
            launch_text(&LAUNCH_ID.to_uppercase(), NONCE, &hash),                  // an uppercase uuid
            launch_text(&LAUNCH_ID.replace('-', ""), NONCE, &hash),                // no hyphens
            launch_text("0a1b2c3d-0000-4000-80000-00000000001", NONCE, &hash),     // hyphens in the wrong place
            launch_text("0a1b2c3d_0000_4000_8000_000000000001", NONCE, &hash),     // not hyphens (same length)
            launch_text("0a1b2c3da0000a4000a8000a000000000001", NONCE, &hash),     // hex where the hyphens go
            launch_text("0a1b2c3d-0000-4000-8000-00000000000g", NONCE, &hash),     // not hex
            launch_text(LAUNCH_ID, &NONCE.to_uppercase(), &hash),                  // an uppercase nonce
            launch_text(LAUNCH_ID, &NONCE[..31], &format!("{hash}0")),             // a short nonce, same length
            launch_text(LAUNCH_ID, NONCE, &hash.to_uppercase()),                   // an uppercase hash
            launch_text(LAUNCH_ID, NONCE, &hash[..63]),                            // a short hash
            format!("{}\0x", launch_text(LAUNCH_ID, NONCE, &hash)),               // another field
            format!("{LAUNCH_ID}x{NONCE}\0{hash}"),                               // no first NUL
            format!("{LAUNCH_ID}\0{NONCE}x{hash}"),                               // no second NUL
            format!("{NONCE}\0{}", fingerprint(KEY)),                             // an enrolment-shaped message
            String::new(),
        ];
        for text in bad {
            assert!(!is_launch_message(text.as_bytes()), "{text:?}");
            let hello = FakeHello::new(Some(KEY));
            assert_eq!(sign(&hello, &collector_with(KEY), "mc-launch-v1", &b64_encode(text.as_bytes())).unwrap_err(), PresenceError::Failed, "{text:?}");
            assert!(hello.calls().is_empty(), "refused before Hello: {text:?}");
        }
    }

    #[test]
    fn a_settings_signature_is_only_over_the_hash_bound_shape() {
        // B8a H2: mc-settings-v1 signs `change_id \0 nonce \0 <64 lowercase hex>` and nothing else
        assert!(purpose_allowed("mc-settings-v1"));
        let hash = "cd".repeat(32);
        let hello = FakeHello::new(Some(KEY));
        let out = sign(&hello, &collector_with(KEY), "mc-settings-v1", &b64_encode(launch_text(LAUNCH_ID, NONCE, &hash).as_bytes())).unwrap();
        let expected = format!("mc-settings-v1\0{}", launch_text(LAUNCH_ID, NONCE, &hash));
        assert_eq!(b64_decode(&out.signature_b64).unwrap().len(), SIGNATURE_BYTES);
        assert_eq!(hello.signed.lock().unwrap().as_slice(), [expected.into_bytes()]);
        let bad = [
            format!("{NONCE}\0{}", fingerprint(KEY)),                // a key-shaped message (enrol/remove)
            launch_text(LAUNCH_ID, NONCE, &hash.to_uppercase()),     // an uppercase hash
            launch_text(LAUNCH_ID, NONCE, &hash[..63]),              // a short hash
            format!("{}\0x", launch_text(LAUNCH_ID, NONCE, &hash)), // another field
            String::new(),
        ];
        for text in bad {
            let hello = FakeHello::new(Some(KEY));
            assert_eq!(sign(&hello, &collector_with(KEY), "mc-settings-v1", &b64_encode(text.as_bytes())).unwrap_err(), PresenceError::Failed, "{text:?}");
            assert!(hello.calls().is_empty(), "refused before Hello: {text:?}");
        }
        // a settings signature needs the collector's key to be this device's, like a launch
        let hello = FakeHello::new(Some(KEY));
        let message = b64_encode(launch_text(LAUNCH_ID, NONCE, &hash).as_bytes());
        assert_eq!(sign(&hello, &collector_with(b"an agent's key"), "mc-settings-v1", &message).unwrap_err(), PresenceError::Mismatch);
    }

    #[test]
    fn an_enrolment_of_this_device_s_own_key_is_signed_whatever_the_collector_holds() {
        // second review item 1: the collector checks a re-confirmation with its last ACCEPTED key, so the app signs one
        // even when the collector's key file holds another key (a swap) or none, and never asks the collector first
        let fp = fingerprint(KEY);
        let message = b64_encode(format!("{NONCE}\0{fp}").as_bytes());
        for collector in [collector_with(b"an agent's key"), FakeCollector(Ok(None)), FakeCollector(Ok(Some(DEMO_FINGERPRINT.to_string()))), FakeCollector(Err(PresenceError::Failed))] {
            let hello = FakeHello::new(Some(KEY));
            assert!(sign(&hello, &collector, "mc-enrol-v1", &message).is_ok());
        }
        // a removal still needs the collector's key to be this one
        let hello = FakeHello::new(Some(KEY));
        assert_eq!(sign(&hello, &collector_with(b"an agent's key"), "mc-remove-v1", &message).unwrap_err(), PresenceError::Mismatch);
        assert!(!hello.calls().contains(&"sign".to_string()));
    }

    #[test]
    fn one_hello_request_at_a_time() {
        let gate = Gate::new();
        let inner = gate.run(|| Ok(gate.run(|| Ok(1)))).unwrap();
        assert_eq!(inner, Err(PresenceError::Failed), "a second call while one is in flight fails at once");
        assert_eq!(gate.run(|| Ok(2)), Ok(2), "released after the first ends");
        assert_eq!(gate.run(|| Err::<(), _>(PresenceError::Cancelled)), Err(PresenceError::Cancelled));
        assert_eq!(gate.run(|| Ok(3)), Ok(3), "released after an error too");
        let caught = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| gate.run(|| -> Result<(), PresenceError> { panic!("boom") })));
        assert!(caught.is_err());
        assert_eq!(gate.run(|| Ok(4)), Ok(4), "released after a panic too");
    }

    #[test]
    fn only_a_single_dialog_that_appeared_after_the_request_is_brought_forward() {
        assert_eq!(the_new_dialog(&[], &[]), None, "not up yet");
        assert_eq!(the_new_dialog(&[], &[7]), Some(7));
        assert_eq!(the_new_dialog(&[5], &[5]), None, "another process's dialog, open before ours");
        assert_eq!(the_new_dialog(&[5], &[5, 7]), Some(7), "ours, beside another process's");
        assert_eq!(the_new_dialog(&[5], &[7]), Some(7));
        assert_eq!(the_new_dialog(&[], &[7, 9]), None, "two new ones: can't tell which is ours");
        assert_eq!(the_new_dialog(&[], &[0]), None, "a null handle is never one");
    }

    #[test]
    fn base64_round_trips_and_has_one_spelling() {
        for len in 0..40usize {
            let data: Vec<u8> = (0..len).map(|i| (i * 37 + 11) as u8).collect();
            let text = b64_encode(&data);
            assert_eq!(b64_decode(&text).as_deref(), Some(data.as_slice()), "{len}");
        }
        assert_eq!(b64_encode(b"foobar"), "Zm9vYmFy");
        assert_eq!(b64_encode(b"fo"), "Zm8=");
        assert_eq!(b64_decode("Zm9="), None, "non-zero pad bits");
        assert_eq!(b64_decode("Zg=a"), None);
        assert_eq!(b64_decode("Z==="), None);
    }

    struct FixedSigner {
        verified: bool,
    }
    impl RequestSigner for FixedSigner {
        fn sign(&self, _m: &str, _p: &str, _b: &str) -> Option<String> {
            Some(format!("v1.0000000000000.{}.mac", "0".repeat(32)))
        }
        fn verify(&self, nonce: &str, status: u16, body: &str, proof: &str) -> bool {
            self.verified && nonce == "0".repeat(32) && status == 200 && body.len() == 64 && proof == "p"
        }
    }

    fn answer(status: &str, headers: &str, body: &str) -> Vec<u8> {
        format!("HTTP/1.1 {status}\r\n{headers}\r\n{body}").into_bytes()
    }

    #[test]
    fn the_collector_fingerprint_needs_a_verified_200_with_a_well_formed_value() {
        let ok = FixedSigner { verified: true };
        let nonce = "0".repeat(32);
        let fp = fingerprint(KEY);
        let body = format!("{{\"enrolled\":true,\"fingerprint\":\"{fp}\"}}");
        let good = answer("200 OK", &format!("content-length: {}\r\nX-MC-Auth-Response: p\r\n", body.len()), &body);
        assert_eq!(fingerprint_from(&good, &nonce, &ok).unwrap(), Some(fp.clone()));
        let none = answer("200 OK", "x-mc-auth-response: p\r\n", "{\"fingerprint\":null}");
        assert_eq!(fingerprint_from(&none, &nonce, &ok).unwrap(), None);
        for raw in [
            answer("200 OK", "", &body),                                                         // no proof
            answer("503 Service Unavailable", "x-mc-auth-response: p\r\n", &body),               // not 200
            answer("200 OK", "x-mc-auth-response: p\r\ntransfer-encoding: chunked\r\n", &body),  // chunked
            answer("200 OK", "x-mc-auth-response: p\r\ncontent-length: 3\r\n", &body),          // wrong length
            answer("200 OK", "x-mc-auth-response: p\r\nx-mc-auth-response: p\r\n", &body),      // two proofs
            answer("200 OK", "x-mc-auth-response: p\r\n", &body.replace(&fp, &fp.to_uppercase())),
            answer("200 OK", "x-mc-auth-response: p\r\n", "{\"fingerprint\":5}"),
            answer("200 OK", "x-mc-auth-response: p\r\n", "{}"),
            answer("200 OK", "x-mc-auth-response: p\r\n", "not json"),
            b"HTTP/2 200\r\n\r\n{}".to_vec(),
            b"garbage".to_vec(),
        ] {
            assert_eq!(fingerprint_from(&raw, &nonce, &ok).unwrap_err(), PresenceError::Failed, "{}", String::from_utf8_lossy(&raw));
        }
        assert_eq!(fingerprint_from(&good, &nonce, &FixedSigner { verified: false }).unwrap_err(), PresenceError::Failed, "a squatter's answer");
    }

    #[test]
    fn only_a_loopback_base_gives_a_port() {
        assert_eq!(loopback_port("http://127.0.0.1:8106"), Some(8106));
        for bad in ["http://127.0.0.1:", "http://127.0.0.1:0", "http://localhost:8106", "https://127.0.0.1:8106", "http://127.0.0.1:8106/x", "http://127.0.0.1:99999"] {
            assert_eq!(loopback_port(bad), None, "{bad}");
        }
    }

    #[test]
    fn the_server_key_does_a_signed_get_and_checks_the_answer() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let fp = fingerprint(KEY);
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 2048];
            let n = stream.read(&mut buf).unwrap();
            let body = format!("{{\"fingerprint\":\"{fp}\"}}");
            let reply = format!("HTTP/1.1 200 OK\r\ncontent-length: {}\r\nx-mc-auth-response: p\r\nconnection: close\r\n\r\n{body}", body.len());
            stream.write_all(reply.as_bytes()).unwrap();
            String::from_utf8_lossy(&buf[..n]).to_string()
        });
        let signer = FixedSigner { verified: true };
        let got = ServerKey { port, signer: &signer }.fingerprint().unwrap();
        assert_eq!(got, Some(fingerprint(KEY)));
        let request = server.join().unwrap();
        assert!(request.starts_with("GET /api/agents/presence HTTP/1.1\r\n"), "{request}");
        assert!(request.contains(&format!("X-MC-Auth: v1.0000000000000.{}.mac\r\n", "0".repeat(32))));
        // the release-build refusal, end to end minus Tauri: a backend (verified answer) whose collector trusts the demo
        // key is a mismatch for status and sign, with no Hello call at all
        for which in ["status", "sign"] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let server = std::thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                let mut buf = [0u8; 2048];
                let _ = stream.read(&mut buf).unwrap();
                let body = format!("{{\"enrolled\":true,\"fingerprint\":\"{DEMO_FINGERPRINT}\"}}");
                let reply = format!("HTTP/1.1 200 OK\r\ncontent-length: {}\r\nx-mc-auth-response: p\r\n\r\n{body}", body.len());
                stream.write_all(reply.as_bytes()).unwrap();
            });
            let hello = FakeHello::new(Some(KEY));
            let key = ServerKey { port, signer: &signer };
            let refused = if which == "status" { status(&hello, &key).map(|_| ()) } else { sign(&hello, &key, "mc-launch-v1", &launch()).map(|_| ()) };
            assert_eq!(refused.unwrap_err(), PresenceError::Mismatch, "{which}");
            assert!(hello.calls().is_empty(), "{which}: no Hello call");
            server.join().unwrap();
        }
        let closed = TcpListener::bind("127.0.0.1:0").unwrap();
        let dead = closed.local_addr().unwrap().port();
        drop(closed);
        assert_eq!(ServerKey { port: dead, signer: &signer }.fingerprint().unwrap_err(), PresenceError::Failed);
    }
}
