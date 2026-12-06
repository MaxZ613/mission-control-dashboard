//! The real [`Launcher`]: resolves the project, spawns the venv Python in a job object, copies its output to
//! `backend.log`. The decisions (which root, which Python, which origins) live in `config.rs`.

use crate::config;
use crate::job::{self, Job};
use crate::logcopy::{self, CappedLog};
use crate::supervisor::{ChildProc, Launcher};
use std::io;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;

pub struct RealLauncher {
    log: Arc<CappedLog>,
    /// The effective `devUrl` from the Tauri config (read at runtime, so a `--config` override is honoured).
    dev_url: Option<String>,
    /// Debug build: the repo the app was built from counts as the project root.
    debug: bool,
    /// Tauri dev mode (`tauri dev`): only then are dev origins set (a `tauri build --debug` exe loads the built files).
    dev: bool,
    /// Overrides `DASHBOARD_BACKEND` (tests; avoids mutating the process environment).
    backend_override: Option<String>,
    log_file: Option<PathBuf>,
}

impl RealLauncher {
    pub fn new(log_file: Option<&Path>, dev_url: Option<String>, debug: bool, dev: bool) -> RealLauncher {
        RealLauncher {
            log: CappedLog::new(Box::new(io::sink()), logcopy::LOG_CAP),
            dev_url,
            debug,
            dev,
            backend_override: None,
            log_file: log_file.map(Path::to_path_buf),
        }
    }

    #[cfg(test)]
    fn with_backend(mut self, backend: &str) -> RealLauncher {
        self.backend_override = Some(backend.to_string());
        self
    }

    /// Each backend start gets its own log file with its own 5 MB cap; the previous one is kept as `backend.log.1`,
    /// so a long run's access log cannot crowd out the next start's crash traceback.
    fn rotate_log(&self) {
        let Some(path) = &self.log_file else { return };
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let mut old = path.clone().into_os_string();
        old.push(".1");
        let _ = std::fs::rename(path, old);
        match std::fs::File::create(path) {
            Ok(file) => self.log.replace_sink(Box::new(file)),
            Err(_) => self.log.replace_sink(Box::new(io::sink())),
        }
    }

    fn env(name: &str) -> Option<String> {
        std::env::var(name).ok()
    }

    fn resolve(&self) -> Result<(PathBuf, PathBuf, config::Backend), String> {
        let backend = config::parse_backend(
            self.backend_override.clone().or_else(|| Self::env("DASHBOARD_BACKEND")).as_deref(),
            self.debug || self.dev,
        )?;
        let exe = std::env::current_exe().ok();
        let root = config::resolve_root(
            Self::env("DASHBOARD_ROOT").as_deref(),
            self.debug,
            Path::new(env!("CARGO_MANIFEST_DIR")),
            exe.as_deref().and_then(Path::parent),
            &config::is_project_root,
        )?;
        if !root.join(backend.script()).is_file() {
            return Err(format!("{} not found", backend.script()));
        }
        let python = config::find_python(
            Self::env("DASHBOARD_PYTHON").as_deref(),
            &root,
            &|p| p.is_file(),
            &config::git_common_checkout,
        )?;
        Ok((root, python, backend))
    }
}

impl Launcher for RealLauncher {
    fn free_port(&self) -> io::Result<u16> {
        // Bind 127.0.0.1:0, read the port, close it. Residual race: another process can take the port before the
        // backend binds it; the backend then exits early and the supervisor retries with a new port.
        let listener = TcpListener::bind("127.0.0.1:0")?;
        Ok(listener.local_addr()?.port())
    }

    fn spawn(&self, port: u16) -> Result<Arc<dyn ChildProc>, String> {
        let (root, python, backend) = self.resolve()?;
        let mut command = Command::new(&python);
        command
            .arg(backend.script())
            .arg("--exit-on-stdin-eof")
            .current_dir(&root)
            .env("DASHBOARD_PORT", port.to_string())
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONUTF8", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        // Dev origins only in debug builds, only from devUrl; a release build also drops an inherited value.
        match config::dev_origins(self.dev_url.as_deref(), self.dev) {
            Some(origins) => command.env("DASHBOARD_DEV_ORIGINS", origins),
            None => command.env_remove("DASHBOARD_DEV_ORIGINS"),
        };
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            // Suspended, so it is in the job before it (the launcher) can start its own child.
            command.creation_flags(crate::CREATE_NO_WINDOW | crate::CREATE_SUSPENDED);
        }
        let mut child = command.spawn().map_err(|e| format!("could not start the backend: {e}"))?;
        let job = match Job::new().and_then(|job| job.assign(&child).map(|()| job)) {
            Ok(job) => job,
            Err(e) => {
                let _ = child.kill();
                return Err(format!("could not put the backend in a job object: {e}"));
            }
        };
        if let Err(e) = job::resume_process(child.id()) {
            job.terminate();
            return Err(format!("could not start the backend: {e}"));
        }
        self.rotate_log();
        self.log.write_chunk(format!("--- backend start: {} {} (port {port}) ---\n", python.display(), backend.script()).as_bytes());
        if let Some(out) = child.stdout.take() {
            let log = self.log.clone();
            thread::spawn(move || logcopy::drain_into(out, &log));
        }
        if let Some(err) = child.stderr.take() {
            let log = self.log.clone();
            thread::spawn(move || logcopy::drain_into(err, &log));
        }
        let stdin = child.stdin.take();
        Ok(Arc::new(RealChild { child: Mutex::new(child), stdin: Mutex::new(stdin), job }))
    }
}

/// The spawned backend plus its job. Dropping it closes the job, which kills whatever is left.
pub struct RealChild {
    child: Mutex<Child>,
    stdin: Mutex<Option<ChildStdin>>,
    job: Job,
}

impl ChildProc for RealChild {
    fn close_stdin(&self) {
        drop(self.stdin.lock().unwrap_or_else(|e| e.into_inner()).take());
    }

    fn try_wait(&self) -> Option<Option<i32>> {
        let mut child = self.child.lock().unwrap_or_else(|e| e.into_inner());
        match child.try_wait() {
            Ok(Some(status)) => Some(status.code()),
            Ok(None) => None,
            Err(_) => Some(None),
        }
    }

    fn terminate(&self) {
        self.job.terminate();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ready::health_ok;
    use crate::supervisor::{Status, Supervisor, Timing};
    use std::time::{Duration, Instant};

    /// Runs the real demo server through the real launcher: start, health 200, backend.log written, graceful stop.
    /// Ignored by default (it starts Python, about 2 s): `cargo test -- --ignored`.
    #[test]
    #[ignore = "starts the real demo server"]
    fn the_real_demo_server_starts_answers_health_and_stops() {
        let log = std::env::temp_dir().join(format!("mc-sidecar-test-{}.log", std::process::id()));
        let launcher = RealLauncher::new(Some(&log), Some("http://127.0.0.1:5177".to_string()), true, true).with_backend("demo");
        let supervisor = Supervisor::new(Arc::new(launcher), Timing::default(), Box::new(|_| {}));
        let base = supervisor.start().expect("the demo server starts");
        let port: u16 = base.rsplit(':').next().unwrap().parse().unwrap();
        assert!(base.starts_with("http://127.0.0.1:"));
        assert!(health_ok(port));
        assert_eq!(supervisor.status(), Status::Running);
        let started = Instant::now();
        supervisor.shutdown();
        assert!(started.elapsed() < Duration::from_secs(5), "stdin EOF stopped it gracefully");
        assert!(!health_ok(port), "the port is closed after the stop");
        let text = std::fs::read_to_string(&log).unwrap();
        assert!(text.contains("--- backend start:") && text.contains("demo_server.py"));
        let _ = std::fs::remove_file(&log);
    }

    #[test]
    fn each_start_gets_a_fresh_log_and_the_old_one_is_kept() {
        let path = std::env::temp_dir().join(format!("mc-rotate-{}.log", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let launcher = RealLauncher::new(Some(&path), None, true, false);
        launcher.rotate_log();
        launcher.log.write_chunk(b"first run");
        launcher.rotate_log();
        launcher.log.write_chunk(b"second run");
        let old = PathBuf::from(format!("{}.1", path.display()));
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "second run");
        assert_eq!(std::fs::read_to_string(&old).unwrap(), "first run");
        assert_eq!(launcher.log.written(), 10, "the cap counts the new file only");
        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_file(&old);
    }
}
