//! `backend.log`: both child pipes are copied into one capped file. Reading never stops (a full pipe would block the
//! child), only writing does.

use std::io::{Read, Write};
use std::sync::{Arc, Mutex};

/// 5 MB (brief S §2.6).
pub const LOG_CAP: u64 = 5 * 1024 * 1024;

/// A writer shared by the stdout and stderr threads that accepts at most `cap` bytes in total and drops the rest.
pub struct CappedLog {
    inner: Mutex<(Box<dyn Write + Send>, u64)>,
    cap: u64,
}

impl CappedLog {
    pub fn new(sink: Box<dyn Write + Send>, cap: u64) -> Arc<CappedLog> {
        Arc::new(CappedLog { inner: Mutex::new((sink, 0)), cap })
    }

    /// Writes as much of `chunk` as still fits under the cap.
    pub fn write_chunk(&self, chunk: &[u8]) {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let (sink, written) = &mut *guard;
        let room = self.cap.saturating_sub(*written) as usize;
        let take = chunk.len().min(room);
        if take > 0 && sink.write_all(&chunk[..take]).is_ok() {
            *written += take as u64;
            let _ = sink.flush();
        }
    }

    /// Starts a new file: a fresh sink with a fresh cap.
    pub fn replace_sink(&self, sink: Box<dyn Write + Send>) {
        *self.inner.lock().unwrap_or_else(|e| e.into_inner()) = (sink, 0);
    }

    #[cfg(test)]
    pub fn written(&self) -> u64 {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).1
    }
}

/// Copies `reader` to the log until EOF or a read error, returning the number of bytes read (not written).
pub fn drain_into(mut reader: impl Read, log: &CappedLog) -> u64 {
    let mut total = 0u64;
    let mut buf = [0u8; 8192];
    loop {
        match reader.read(&mut buf) {
            Ok(0) => return total,
            Ok(n) => {
                total += n as u64;
                log.write_chunk(&buf[..n]);
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {}
            Err(_) => return total,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    /// A sink the test can read back after the log owns it.
    #[derive(Clone, Default)]
    struct Shared(Arc<Mutex<Vec<u8>>>);
    impl Write for Shared {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn writing_stops_at_the_cap_but_the_pipe_is_drained_to_the_end() {
        let sink = Shared::default();
        let log = CappedLog::new(Box::new(sink.clone()), 10_000);
        let data: Vec<u8> = (0..100_000u32).map(|i| (i % 251) as u8).collect();
        let mut cursor = Cursor::new(data.clone());
        let read = drain_into(&mut cursor, &log);
        assert_eq!(read, 100_000, "every byte was read");
        assert_eq!(cursor.position(), 100_000);
        assert_eq!(log.written(), 10_000);
        assert_eq!(sink.0.lock().unwrap().as_slice(), &data[..10_000], "the first bytes are kept, in order");
    }

    #[test]
    fn two_pipes_share_one_cap() {
        let sink = Shared::default();
        let log = CappedLog::new(Box::new(sink.clone()), 1000);
        let (a, b) = (log.clone(), log.clone());
        let ta = std::thread::spawn(move || drain_into(Cursor::new(vec![b'a'; 4000]), &a));
        let tb = std::thread::spawn(move || drain_into(Cursor::new(vec![b'b'; 4000]), &b));
        assert_eq!(ta.join().unwrap() + tb.join().unwrap(), 8000);
        assert_eq!(log.written(), 1000);
        assert_eq!(sink.0.lock().unwrap().len(), 1000);
    }

    #[test]
    fn a_failing_sink_does_not_stop_the_drain() {
        struct Broken;
        impl Write for Broken {
            fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
                Err(std::io::Error::other("disk full"))
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        let log = CappedLog::new(Box::new(Broken), 1000);
        assert_eq!(drain_into(Cursor::new(vec![1u8; 50_000]), &log), 50_000);
        assert_eq!(log.written(), 0);
    }
}
