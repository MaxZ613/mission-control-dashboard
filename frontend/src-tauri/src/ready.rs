//! Readiness: a minimal HTTP/1.1 client over `TcpStream` (no HTTP crate: one GET to a loopback server) and the polling loop.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::{Duration, Instant};

/// How long to keep polling `/api/health`, and how often (brief S §2.8).
pub const READY_BUDGET: Duration = Duration::from_secs(20);
pub const POLL_INTERVAL: Duration = Duration::from_millis(200);

/// One `GET /api/health` with `Host: 127.0.0.1:<port>` and no `Origin`. True only for a 200.
pub fn health_ok(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(500)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    let request = format!("GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAccept: */*\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    // The status line is the first thing in the response; a few bytes are enough.
    let mut head = [0u8; 16];
    let mut filled = 0;
    while filled < head.len() {
        match stream.read(&mut head[filled..]) {
            Ok(0) | Err(_) => break,
            Ok(n) => filled += n,
        }
    }
    is_http_200(&head[..filled])
}

fn is_http_200(head: &[u8]) -> bool {
    head.starts_with(b"HTTP/1.1 200") || head.starts_with(b"HTTP/1.0 200")
}

/// Why `wait_ready` stopped.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ready {
    /// Health answered 200.
    Up,
    /// The child exited first (with this code).
    Exited(Option<i32>),
    /// The budget ran out.
    TimedOut,
    /// `cancelled()` became true (app shutting down).
    Cancelled,
}

/// Polls `probe` until it is true. The child is checked **before** each probe so an early exit is noticed at once
/// (and a port answering because something else took it is never mistaken for our child: the exit check wins).
pub fn wait_ready(
    probe: &mut dyn FnMut() -> bool,
    child_exit: &mut dyn FnMut() -> Option<Option<i32>>,
    cancelled: &dyn Fn() -> bool,
    budget: Duration,
    interval: Duration,
) -> Ready {
    let deadline = Instant::now() + budget;
    loop {
        if cancelled() {
            return Ready::Cancelled;
        }
        if let Some(code) = child_exit() {
            return Ready::Exited(code);
        }
        if probe() {
            return Ready::Up;
        }
        if Instant::now() >= deadline {
            return Ready::TimedOut;
        }
        std::thread::sleep(interval);
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::Arc;
    use std::thread;

    /// What the fake server does with each connection.
    #[derive(Clone, Copy)]
    pub enum Mode {
        /// 503 for the first `n` requests, then 200.
        Warmup(usize),
        /// Always 503.
        Always503,
        /// Accept and close without answering.
        Close,
    }

    pub struct FakeServer {
        pub port: u16,
        pub hits: Arc<AtomicUsize>,
        stop: Arc<AtomicBool>,
        seen: Arc<std::sync::Mutex<Vec<String>>>,
    }

    impl FakeServer {
        pub fn start(mode: Mode) -> FakeServer {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            listener.set_nonblocking(true).unwrap();
            let port = listener.local_addr().unwrap().port();
            let hits = Arc::new(AtomicUsize::new(0));
            let stop = Arc::new(AtomicBool::new(false));
            let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
            let (h, s, sn) = (hits.clone(), stop.clone(), seen.clone());
            thread::spawn(move || {
                while !s.load(Ordering::SeqCst) {
                    match listener.accept() {
                        Ok((mut conn, _)) => {
                            conn.set_nonblocking(false).unwrap();
                            let n = h.fetch_add(1, Ordering::SeqCst);
                            let mut buf = [0u8; 2048];
                            let _ = conn.set_read_timeout(Some(Duration::from_secs(2)));
                            let len = conn.read(&mut buf).unwrap_or(0);
                            sn.lock().unwrap().push(String::from_utf8_lossy(&buf[..len]).into_owned());
                            let status = match mode {
                                Mode::Close => continue,
                                Mode::Always503 => "503 Service Unavailable",
                                Mode::Warmup(k) if n < k => "503 Service Unavailable",
                                Mode::Warmup(_) => "200 OK",
                            };
                            let _ = write!(conn, "HTTP/1.1 {status}\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}");
                        }
                        Err(_) => thread::sleep(Duration::from_millis(5)),
                    }
                }
            });
            FakeServer { port, hits, stop, seen }
        }

        pub fn requests(&self) -> Vec<String> {
            self.seen.lock().unwrap().clone()
        }
    }

    impl Drop for FakeServer {
        fn drop(&mut self) {
            self.stop.store(true, Ordering::SeqCst);
        }
    }

    const FAST: Duration = Duration::from_millis(10);

    fn run(server_port: u16, budget: Duration) -> Ready {
        wait_ready(&mut || health_ok(server_port), &mut || None, &|| false, budget, FAST)
    }

    #[test]
    fn ready_after_503s_and_request_shape() {
        let server = FakeServer::start(Mode::Warmup(3));
        assert_eq!(run(server.port, Duration::from_secs(5)), Ready::Up);
        assert_eq!(server.hits.load(Ordering::SeqCst), 4);
        let request = &server.requests()[0];
        assert!(request.starts_with("GET /api/health HTTP/1.1\r\n"));
        assert!(request.contains(&format!("Host: 127.0.0.1:{}\r\n", server.port)));
        assert!(!request.to_ascii_lowercase().contains("origin:"), "the probe sends no Origin");
    }

    #[test]
    fn a_503_forever_spends_the_budget_and_a_closed_connection_never_counts() {
        let always = FakeServer::start(Mode::Always503);
        let started = Instant::now();
        assert_eq!(run(always.port, Duration::from_millis(300)), Ready::TimedOut);
        assert!(started.elapsed() >= Duration::from_millis(300));
        let closing = FakeServer::start(Mode::Close);
        assert_eq!(run(closing.port, Duration::from_millis(300)), Ready::TimedOut);
        // Nothing listening at all (the port of a dropped listener).
        let dead = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        assert_eq!(run(dead, Duration::from_millis(100)), Ready::TimedOut);
    }

    #[test]
    fn an_exit_or_cancel_beats_a_healthy_port() {
        let server = FakeServer::start(Mode::Warmup(0));
        let r = wait_ready(&mut || health_ok(server.port), &mut || Some(Some(3)), &|| false, Duration::from_secs(5), FAST);
        assert_eq!(r, Ready::Exited(Some(3)));
        assert_eq!(server.hits.load(Ordering::SeqCst), 0, "the exit is checked before the first probe");
        let r = wait_ready(&mut || health_ok(server.port), &mut || None, &|| true, Duration::from_secs(5), FAST);
        assert_eq!(r, Ready::Cancelled);
    }

    #[test]
    fn only_a_200_status_line_counts() {
        assert!(is_http_200(b"HTTP/1.1 200 OK\r\n"));
        assert!(!is_http_200(b"HTTP/1.1 204 No"));
        assert!(!is_http_200(b"HTTP/1.1 503 Ser"));
        assert!(!is_http_200(b""));
    }
}
