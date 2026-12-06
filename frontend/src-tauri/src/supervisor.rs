//! The backend's life cycle: start (with retry), wait for health, watch for an unexpected exit, stop gracefully,
//! restart. Everything OS-specific sits behind [`Launcher`] and [`ChildProc`], so the sequences are tested with fakes.

use crate::ready::{self, Ready};
use std::io;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread;
use std::time::{Duration, Instant};

/// How many times a start is tried when the child exits within the readiness window (a port taken in between).
pub const START_ATTEMPTS: usize = 3;

/// A started backend process (and its job).
pub trait ChildProc: Send + Sync {
    /// Closes the child's stdin: the server's graceful-stop signal (EOF).
    fn close_stdin(&self);
    /// `Some(exit code)` once the child has exited (the code is `None` when the OS gave none).
    fn try_wait(&self) -> Option<Option<i32>>;
    /// Ends the child and everything it started (the job object).
    fn terminate(&self);
}

/// Everything the supervisor needs from the outside world.
pub trait Launcher: Send + Sync {
    fn free_port(&self) -> io::Result<u16>;
    /// Starts the backend on `port`. An `Err` (no Python, no script, ...) is final: it is not retried.
    fn spawn(&self, port: u16) -> Result<Arc<dyn ChildProc>, String>;
    /// True when `GET /api/health` answers 200.
    fn probe(&self, port: u16) -> bool {
        ready::health_ok(port)
    }
}

#[derive(Debug, Clone, Copy)]
pub struct Timing {
    pub ready_budget: Duration,
    pub poll: Duration,
    /// How long a graceful stop waits for the child before the job is terminated.
    pub grace: Duration,
}

impl Default for Timing {
    fn default() -> Self {
        Timing { ready_budget: ready::READY_BUDGET, poll: ready::POLL_INTERVAL, grace: Duration::from_secs(4) }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Starting,
    Running,
    Exited,
}

impl Status {
    pub fn as_str(self) -> &'static str {
        match self {
            Status::Starting => "starting",
            Status::Running => "running",
            Status::Exited => "exited",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StopOutcome {
    /// The child exited by itself after its stdin closed.
    Graceful,
    /// It did not within the grace period, so the job was terminated.
    Terminated,
}

/// After `terminate`, how long to wait for the OS to report the exit. The job object ends the tree at once, so this only
/// bounds a very slow report: with the 4 s grace the forced close is at most 5 s, 2 s under the 7 s the app-close check
/// allows (it was 2 s of reap, 1 s of headroom).
pub const REAP: Duration = Duration::from_secs(1);

/// Closes stdin, waits up to `grace` for the child to exit, then terminates (never kills by name).
pub fn stop_graceful(child: &dyn ChildProc, grace: Duration, poll: Duration) -> StopOutcome {
    child.close_stdin();
    let deadline = Instant::now() + grace;
    while Instant::now() < deadline {
        if child.try_wait().is_some() {
            return StopOutcome::Graceful;
        }
        thread::sleep(poll.min(Duration::from_millis(25)));
    }
    if child.try_wait().is_some() {
        return StopOutcome::Graceful;
    }
    child.terminate();
    // Reap: give the OS a moment to report the exit.
    let reap = Instant::now() + REAP;
    while Instant::now() < reap && child.try_wait().is_none() {
        thread::sleep(Duration::from_millis(10));
    }
    StopOutcome::Terminated
}

struct State {
    status: Status,
    base: Option<String>,
    error: Option<String>,
    generation: u64,
}

struct Running {
    child: Arc<dyn ChildProc>,
    /// Set before an intended stop, so the watcher does not report it as unexpected.
    stopping: Arc<AtomicBool>,
}

pub struct Supervisor {
    launcher: Arc<dyn Launcher>,
    timing: Timing,
    state: Mutex<State>,
    changed: Condvar,
    /// Held for the whole of start / restart / shutdown, so they never interleave.
    lifecycle: Mutex<()>,
    current: Mutex<Option<Running>>,
    cancelled: AtomicBool,
    /// Called (once per exit) when the child exits unexpectedly while running.
    on_exit: Box<dyn Fn(Option<i32>) + Send + Sync>,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

impl Supervisor {
    pub fn new(launcher: Arc<dyn Launcher>, timing: Timing, on_exit: Box<dyn Fn(Option<i32>) + Send + Sync>) -> Arc<Supervisor> {
        Arc::new(Supervisor {
            launcher,
            timing,
            state: Mutex::new(State { status: Status::Starting, base: None, error: None, generation: 0 }),
            changed: Condvar::new(),
            lifecycle: Mutex::new(()),
            current: Mutex::new(None),
            cancelled: AtomicBool::new(false),
            on_exit,
        })
    }

    pub fn status(&self) -> Status {
        lock(&self.state).status
    }

    /// Waits while the backend is starting, then returns its URL, or the reason it is not there. It never returns a URL
    /// before health answered 200: `Running` is only set after that.
    pub fn wait_base(&self) -> Result<String, String> {
        let mut state = lock(&self.state);
        while state.status == Status::Starting {
            state = self.changed.wait(state).unwrap_or_else(|e| e.into_inner());
        }
        match (state.status, &state.base) {
            (Status::Running, Some(base)) => Ok(base.clone()),
            _ => Err(state.error.clone().unwrap_or_else(|| "backend exited".to_string())),
        }
    }

    /// Starts the backend and waits for it (call from a worker thread). Returns the base URL.
    pub fn start(self: &Arc<Self>) -> Result<String, String> {
        let _guard = lock(&self.lifecycle);
        if self.cancelled.load(Ordering::SeqCst) {
            return Err("shutting down".to_string());
        }
        self.begin(true);
        self.stop_current(); // normally nothing: a start that raced a restart must not leak the other's backend
        self.start_locked()
    }

    /// Stops the child gracefully, then starts a new one on a new port.
    ///
    /// Single flight: a restart asked for while a start or restart is in progress, or that waited behind one that
    /// completed, returns that one's outcome instead of killing the fresh backend it just produced.
    pub fn restart(self: &Arc<Self>) -> Result<String, String> {
        let seen = {
            let state = lock(&self.state);
            // generation 0: nothing has started yet (the setup thread has not taken the lock), so there is nothing to join.
            if state.status == Status::Starting && state.generation > 0 {
                drop(state);
                return self.wait_base();
            }
            state.generation
        };
        let _guard = lock(&self.lifecycle);
        if lock(&self.state).generation != seen {
            return self.wait_base();
        }
        if self.cancelled.load(Ordering::SeqCst) {
            return Err("shutting down".to_string());
        }
        self.begin(true);
        self.stop_current();
        self.start_locked()
    }

    /// Final stop (app exit): cancels a start in progress, stops the child gracefully. Idempotent.
    pub fn shutdown(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
        // Report `exited` at once (a stop can take seconds), under a new generation so the watcher stays quiet.
        {
            let mut state = lock(&self.state);
            state.generation += 1;
            state.status = Status::Exited;
            state.base = None;
            state.error = Some("shutting down".to_string());
            self.changed.notify_all();
        }
        let _guard = lock(&self.lifecycle);
        self.stop_current();
        self.finish(Err("shutting down".to_string()));
    }

    /// `shutdown` on a worker thread, waited for at most `limit`: true when it finished. The `RunEvent::Exit` safety net
    /// uses it: a restart in the middle of its graceful stop holds the lifecycle lock for seconds, and the exit must not
    /// wait for it (the kill-on-close job ends the backend with the process anyway).
    pub fn shutdown_within(self: &Arc<Self>, limit: Duration) -> bool {
        let (done, finished) = std::sync::mpsc::channel();
        let this = Arc::clone(self);
        thread::spawn(move || {
            this.shutdown();
            let _ = done.send(());
        });
        finished.recv_timeout(limit).is_ok()
    }

    /// Marks the state `Starting` under a new generation (so an older watcher stops reporting). With `quiet`, the
    /// running child is also flagged as being stopped on purpose.
    fn begin(&self, quiet: bool) {
        if quiet {
            if let Some(running) = lock(&self.current).as_ref() {
                running.stopping.store(true, Ordering::SeqCst);
            }
        }
        let mut state = lock(&self.state);
        state.generation += 1;
        state.status = Status::Starting;
        state.base = None;
        state.error = None;
        self.changed.notify_all();
    }

    fn finish(&self, outcome: Result<String, String>) {
        let mut state = lock(&self.state);
        match outcome {
            Ok(base) => {
                state.status = Status::Running;
                state.base = Some(base);
                state.error = None;
            }
            Err(error) => {
                state.status = Status::Exited;
                state.base = None;
                state.error = Some(error);
            }
        }
        self.changed.notify_all();
    }

    fn stop_current(&self) {
        let running = lock(&self.current).take();
        if let Some(running) = running {
            running.stopping.store(true, Ordering::SeqCst);
            stop_graceful(&*running.child, self.timing.grace, self.timing.poll);
            // Mop up anything the child left behind (the launcher's real interpreter).
            running.child.terminate();
        }
    }

    fn start_locked(self: &Arc<Self>) -> Result<String, String> {
        // A panic must not leave the state at Starting forever (get_api_base would hang).
        let attempt = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| self.try_start()))
            .unwrap_or_else(|_| Err("backend start failed unexpectedly".to_string()));
        match attempt {
            Ok((base, child, stopping)) => {
                // Running is set before the watcher starts, so an exit it sees can never be overwritten.
                let generation = {
                    self.finish(Ok(base.clone()));
                    lock(&self.state).generation
                };
                self.watch(child, stopping, generation);
                Ok(base)
            }
            Err(error) => {
                self.finish(Err(error.clone()));
                Err(error)
            }
        }
    }

    #[allow(clippy::type_complexity)]
    fn try_start(self: &Arc<Self>) -> Result<(String, Arc<dyn ChildProc>, Arc<AtomicBool>), String> {
        if self.cancelled.load(Ordering::SeqCst) {
            return Err("shutting down".to_string());
        }
        let mut last = "backend exited during start".to_string();
        for _ in 0..START_ATTEMPTS {
            let port = self.launcher.free_port().map_err(|e| format!("no free port: {e}"))?;
            let child = self.launcher.spawn(port)?;
            let ready = ready::wait_ready(
                &mut || self.launcher.probe(port),
                &mut || child.try_wait(),
                &|| self.cancelled.load(Ordering::SeqCst),
                self.timing.ready_budget,
                self.timing.poll,
            );
            match ready {
                Ready::Up => {
                    let stopping = Arc::new(AtomicBool::new(false));
                    *lock(&self.current) = Some(Running { child: child.clone(), stopping: stopping.clone() });
                    return Ok((format!("http://127.0.0.1:{port}"), child, stopping));
                }
                Ready::Exited(code) => {
                    child.terminate();
                    last = match code {
                        Some(code) => format!("backend exited during start (code {code})"),
                        None => "backend exited during start".to_string(),
                    };
                }
                Ready::TimedOut => {
                    child.terminate();
                    return Err(format!("backend not ready after {} s", self.timing.ready_budget.as_secs()));
                }
                Ready::Cancelled => {
                    stop_graceful(&*child, self.timing.grace, self.timing.poll);
                    child.terminate();
                    return Err("shutting down".to_string());
                }
            }
        }
        Err(last)
    }

    /// Watches a running child; an exit nobody asked for becomes `Exited` plus an `on_exit` call.
    fn watch(self: &Arc<Self>, child: Arc<dyn ChildProc>, stopping: Arc<AtomicBool>, generation: u64) {
        let this = self.clone();
        thread::spawn(move || loop {
            thread::sleep(this.timing.poll.min(Duration::from_millis(100)));
            if stopping.load(Ordering::SeqCst) {
                return;
            }
            let Some(code) = child.try_wait() else { continue };
            let mut state = lock(&this.state);
            if stopping.load(Ordering::SeqCst) || state.generation != generation {
                return;
            }
            state.status = Status::Exited;
            state.base = None;
            state.error = Some("backend exited".to_string());
            this.changed.notify_all();
            drop(state);
            child.terminate(); // anything the dead launcher left behind
            (this.on_exit)(code);
            return;
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::VecDeque;
    use std::sync::atomic::{AtomicU32, AtomicUsize};
    use std::sync::mpsc;

    struct Fake {
        exit: Mutex<Option<Option<i32>>>,
        exits_on_eof: bool,
        eof: AtomicBool,
        terminated: AtomicBool,
    }

    impl Fake {
        fn new(_pid: u32, exits_on_eof: bool) -> Arc<Fake> {
            Arc::new(Fake { exit: Mutex::new(None), exits_on_eof, eof: AtomicBool::new(false), terminated: AtomicBool::new(false) })
        }
        fn exited(pid: u32, code: i32) -> Arc<Fake> {
            let f = Fake::new(pid, true);
            *f.exit.lock().unwrap() = Some(Some(code));
            f
        }
        fn crash(&self, code: i32) {
            *self.exit.lock().unwrap() = Some(Some(code));
        }
    }

    impl ChildProc for Fake {
        fn close_stdin(&self) {
            self.eof.store(true, Ordering::SeqCst);
            if self.exits_on_eof {
                *self.exit.lock().unwrap() = Some(Some(0));
            }
        }
        fn try_wait(&self) -> Option<Option<i32>> {
            *self.exit.lock().unwrap()
        }
        fn terminate(&self) {
            self.terminated.store(true, Ordering::SeqCst);
            let mut exit = self.exit.lock().unwrap();
            if exit.is_none() {
                *exit = Some(Some(1));
            }
        }
    }

    struct FakeLauncher {
        spawns: Mutex<VecDeque<Result<Arc<Fake>, String>>>,
        spawned: Mutex<Vec<(u16, Arc<Fake>)>>,
        next_port: AtomicU32,
        healthy: Arc<AtomicBool>,
        attempts: AtomicUsize,
    }

    impl FakeLauncher {
        fn new(spawns: Vec<Result<Arc<Fake>, String>>, healthy: bool) -> Arc<FakeLauncher> {
            Arc::new(FakeLauncher {
                spawns: Mutex::new(spawns.into()),
                spawned: Mutex::new(Vec::new()),
                next_port: AtomicU32::new(41000),
                healthy: Arc::new(AtomicBool::new(healthy)),
                attempts: AtomicUsize::new(0),
            })
        }
    }

    impl Launcher for FakeLauncher {
        fn free_port(&self) -> io::Result<u16> {
            Ok(self.next_port.fetch_add(1, Ordering::SeqCst) as u16)
        }
        fn spawn(&self, port: u16) -> Result<Arc<dyn ChildProc>, String> {
            self.attempts.fetch_add(1, Ordering::SeqCst);
            let next = self.spawns.lock().unwrap().pop_front().unwrap_or_else(|| Err("no more spawns queued".to_string()));
            let fake = next?;
            self.spawned.lock().unwrap().push((port, fake.clone()));
            Ok(fake)
        }
        fn probe(&self, _port: u16) -> bool {
            self.healthy.load(Ordering::SeqCst)
        }
    }

    /// F5: the real server stops on stdin EOF in about 0.7 s (measured, five runs), so 4 s is a wide margin; a frozen
    /// backend then costs the user at most 4 s + the reap, under the 7 s the app-close check allows.
    #[test]
    fn the_default_grace_is_four_seconds() {
        assert_eq!(Timing::default().grace, Duration::from_secs(4));
    }

    /// The forced close (a frozen backend) is the grace plus the reap: at most 5 s, 2 s under the 7 s the check allows.
    #[test]
    fn a_forced_close_has_two_seconds_of_headroom() {
        assert_eq!(REAP, Duration::from_secs(1));
        assert!(Timing::default().grace + REAP <= Duration::from_secs(5));
    }

    fn fast() -> Timing {
        Timing { ready_budget: Duration::from_millis(400), poll: Duration::from_millis(10), grace: Duration::from_millis(300) }
    }

    fn exits() -> (Box<dyn Fn(Option<i32>) + Send + Sync>, Arc<Mutex<Vec<Option<i32>>>>) {
        let seen = Arc::new(Mutex::new(Vec::new()));
        let s = seen.clone();
        (Box::new(move |code| s.lock().unwrap().push(code)), seen)
    }

    fn wait_until(what: &str, mut cond: impl FnMut() -> bool) {
        let end = Instant::now() + Duration::from_secs(3);
        while Instant::now() < end {
            if cond() {
                return;
            }
            thread::sleep(Duration::from_millis(10));
        }
        panic!("timed out waiting for: {what}");
    }

    #[test]
    fn graceful_stop_waits_for_exit_and_terminates_a_child_that_ignores_eof() {
        let polite = Fake::new(1, true);
        assert_eq!(stop_graceful(&*polite, Duration::from_secs(2), Duration::from_millis(5)), StopOutcome::Graceful);
        assert!(polite.eof.load(Ordering::SeqCst), "stdin was closed first");
        assert!(!polite.terminated.load(Ordering::SeqCst), "no terminate when the child left by itself");

        let stubborn = Fake::new(2, false);
        let started = Instant::now();
        assert_eq!(stop_graceful(&*stubborn, Duration::from_millis(200), Duration::from_millis(5)), StopOutcome::Terminated);
        assert!(started.elapsed() >= Duration::from_millis(200), "it waited for the whole grace period");
        assert!(stubborn.eof.load(Ordering::SeqCst) && stubborn.terminated.load(Ordering::SeqCst));
    }

    #[test]
    fn a_start_that_exits_at_once_is_retried_on_a_new_port() {
        let good = Fake::new(30, true);
        let launcher = FakeLauncher::new(vec![Ok(Fake::exited(10, 1)), Ok(Fake::exited(20, 1)), Ok(good)], true);
        let (cb, exited) = exits();
        let sup = Supervisor::new(launcher.clone(), fast(), cb);
        assert_eq!(sup.start(), Ok("http://127.0.0.1:41002".to_string()));
        let ports: Vec<u16> = launcher.spawned.lock().unwrap().iter().map(|(p, _)| *p).collect();
        assert_eq!(ports, vec![41000, 41001, 41002], "each attempt used a new port");
        assert_eq!(sup.status(), Status::Running);
        assert!(exited.lock().unwrap().is_empty(), "start-up failures are not backend-exited events");
        sup.shutdown();
    }

    #[test]
    fn three_early_exits_give_up_with_the_reason() {
        let launcher = FakeLauncher::new(vec![Ok(Fake::exited(1, 7)), Ok(Fake::exited(2, 7)), Ok(Fake::exited(3, 7))], true);
        let sup = Supervisor::new(launcher.clone(), fast(), exits().0);
        assert_eq!(sup.start(), Err("backend exited during start (code 7)".to_string()));
        assert_eq!(launcher.attempts.load(Ordering::SeqCst), START_ATTEMPTS);
        assert_eq!(sup.status(), Status::Exited);
        assert_eq!(sup.wait_base(), Err("backend exited during start (code 7)".to_string()));
    }

    #[test]
    fn a_spawn_error_is_final_and_reaches_get_api_base_unchanged() {
        let reason = "python not found: expected C:\\x\\.venv\\Scripts\\python.exe".to_string();
        let launcher = FakeLauncher::new(vec![Err(reason.clone())], true);
        let sup = Supervisor::new(launcher.clone(), fast(), exits().0);
        assert_eq!(sup.start(), Err(reason.clone()));
        assert_eq!(launcher.attempts.load(Ordering::SeqCst), 1, "no retry for a missing Python");
        assert_eq!(sup.wait_base(), Err(reason));
        assert_eq!(sup.status().as_str(), "exited");
    }

    #[test]
    fn get_api_base_waits_for_health_and_never_returns_early() {
        let launcher = FakeLauncher::new(vec![Ok(Fake::new(5, true))], false);
        let healthy = launcher.healthy.clone();
        let mut timing = fast();
        timing.ready_budget = Duration::from_secs(5);
        let sup = Supervisor::new(launcher, timing, exits().0);
        assert_eq!(sup.status().as_str(), "starting");
        let starter = {
            let sup = sup.clone();
            thread::spawn(move || sup.start())
        };
        let (tx, rx) = mpsc::channel();
        let waiter = {
            let sup = sup.clone();
            thread::spawn(move || tx.send(sup.wait_base()).unwrap())
        };
        thread::sleep(Duration::from_millis(250));
        assert!(rx.try_recv().is_err(), "still waiting while health is not 200");
        assert_eq!(sup.status(), Status::Starting);
        healthy.store(true, Ordering::SeqCst);
        assert_eq!(rx.recv_timeout(Duration::from_secs(3)).unwrap(), Ok("http://127.0.0.1:41000".to_string()));
        waiter.join().unwrap();
        starter.join().unwrap().unwrap();
        assert_eq!(sup.status().as_str(), "running");
        sup.shutdown();
    }

    #[test]
    fn a_backend_that_never_gets_healthy_spends_the_budget_and_is_terminated() {
        let child = Fake::new(8, true);
        let launcher = FakeLauncher::new(vec![Ok(child.clone())], false);
        let sup = Supervisor::new(launcher, fast(), exits().0);
        let started = Instant::now();
        assert_eq!(sup.start(), Err("backend not ready after 0 s".to_string()));
        assert!(started.elapsed() >= Duration::from_millis(400));
        assert!(child.terminated.load(Ordering::SeqCst));
        assert_eq!(sup.status(), Status::Exited);
    }

    #[test]
    fn an_unexpected_exit_is_reported_once_and_cleans_up() {
        let child = Fake::new(9, true);
        let launcher = FakeLauncher::new(vec![Ok(child.clone())], true);
        let (cb, exited) = exits();
        let sup = Supervisor::new(launcher, fast(), cb);
        sup.start().unwrap();
        child.crash(5);
        wait_until("backend-exited", || !exited.lock().unwrap().is_empty());
        thread::sleep(Duration::from_millis(100));
        assert_eq!(*exited.lock().unwrap(), vec![Some(5)], "exactly one event, with the code");
        assert_eq!(sup.status(), Status::Exited);
        assert_eq!(sup.wait_base(), Err("backend exited".to_string()));
        assert!(child.terminated.load(Ordering::SeqCst), "the job is terminated to catch leftovers");
        sup.shutdown();
        assert_eq!(exited.lock().unwrap().len(), 1);
    }

    #[test]
    fn restart_stops_gracefully_uses_a_new_port_and_is_not_an_unexpected_exit() {
        let first = Fake::new(11, true);
        let second = Fake::new(12, true);
        let launcher = FakeLauncher::new(vec![Ok(first.clone()), Ok(second.clone())], true);
        let (cb, exited) = exits();
        let sup = Supervisor::new(launcher, fast(), cb);
        assert_eq!(sup.start(), Ok("http://127.0.0.1:41000".to_string()));
        assert_eq!(sup.restart(), Ok("http://127.0.0.1:41001".to_string()));
        assert!(first.eof.load(Ordering::SeqCst), "the old child got EOF");
        assert_eq!(sup.wait_base(), Ok("http://127.0.0.1:41001".to_string()));
        thread::sleep(Duration::from_millis(150));
        assert!(exited.lock().unwrap().is_empty(), "a restart is not backend-exited");
        // A crash of the new child after the restart is reported.
        second.crash(2);
        wait_until("event for the new child", || !exited.lock().unwrap().is_empty());
        assert_eq!(*exited.lock().unwrap(), vec![Some(2)]);
        // And restart works again from the exited state.
        assert!(sup.restart().is_err(), "no more spawns queued: the failure is reported, not a hang");
        sup.shutdown();
    }

    #[test]
    fn shutdown_stops_the_child_quietly_and_cancels_a_start_in_progress() {
        let child = Fake::new(13, true);
        let launcher = FakeLauncher::new(vec![Ok(child.clone())], true);
        let (cb, exited) = exits();
        let sup = Supervisor::new(launcher, fast(), cb);
        sup.start().unwrap();
        sup.shutdown();
        assert!(child.eof.load(Ordering::SeqCst));
        thread::sleep(Duration::from_millis(150));
        assert!(exited.lock().unwrap().is_empty(), "shutting down is not an unexpected exit");
        assert_eq!(sup.status(), Status::Exited);
        sup.shutdown(); // idempotent
        assert_eq!(sup.start(), Err("shutting down".to_string()), "nothing starts after shutdown");

        // A start that is still waiting for health is cancelled.
        let slow_child = Fake::new(14, true);
        let launcher = FakeLauncher::new(vec![Ok(slow_child.clone())], false);
        let mut timing = fast();
        timing.ready_budget = Duration::from_secs(30);
        let sup = Supervisor::new(launcher, timing, exits().0);
        let starter = {
            let sup = sup.clone();
            thread::spawn(move || sup.start())
        };
        wait_until("child spawned", || sup.status() == Status::Starting);
        thread::sleep(Duration::from_millis(100));
        let started = Instant::now();
        sup.shutdown();
        assert_eq!(starter.join().unwrap(), Err("shutting down".to_string()));
        assert!(started.elapsed() < Duration::from_secs(5));
        assert!(slow_child.eof.load(Ordering::SeqCst) || slow_child.terminated.load(Ordering::SeqCst));
    }

    #[test]
    fn shutdown_within_gives_up_waiting_for_a_busy_lifecycle_but_still_finishes() {
        let child = Fake::new(40, true);
        let launcher = FakeLauncher::new(vec![Ok(child.clone())], true);
        let sup = Supervisor::new(launcher, fast(), exits().0);
        sup.start().unwrap();
        let busy = lock(&sup.lifecycle); // a restart in the middle of its stop holds this
        let started = Instant::now();
        assert!(!sup.shutdown_within(Duration::from_millis(150)), "it did not wait for the lock");
        assert!(started.elapsed() < Duration::from_secs(2));
        assert_eq!(sup.status(), Status::Exited, "the state already says so");
        drop(busy);
        wait_until("the shutdown thread stopped the child", || child.eof.load(Ordering::SeqCst));
        assert!(sup.shutdown_within(Duration::from_secs(3)), "idle: it finishes in time");
    }

    #[test]
    fn a_start_that_raced_a_restart_does_not_leak_the_other_backend() {
        let first = Fake::new(1, true);
        let second = Fake::new(2, true);
        let launcher = FakeLauncher::new(vec![Ok(first.clone()), Ok(second.clone())], true);
        let sup = Supervisor::new(launcher, fast(), exits().0);
        sup.restart().unwrap(); // the restart wins the lifecycle lock before the setup thread's start()
        sup.start().unwrap();
        assert!(first.eof.load(Ordering::SeqCst), "the first backend was stopped, not orphaned");
        assert_eq!(sup.wait_base(), Ok("http://127.0.0.1:41001".to_string()));
        sup.shutdown();
    }

    #[test]
    fn a_panic_while_starting_ends_the_wait_instead_of_hanging() {
        struct Boom;
        impl Launcher for Boom {
            fn free_port(&self) -> io::Result<u16> {
                panic!("boom")
            }
            fn spawn(&self, _: u16) -> Result<Arc<dyn ChildProc>, String> {
                unreachable!()
            }
        }
        let sup = Supervisor::new(Arc::new(Boom), fast(), exits().0);
        assert_eq!(sup.start(), Err("backend start failed unexpectedly".to_string()));
        assert_eq!(sup.wait_base(), Err("backend start failed unexpectedly".to_string()));
        assert_eq!(sup.status(), Status::Exited);
    }

    #[test]
    fn concurrent_restarts_and_get_api_base_share_one_new_backend() {
        let first = Fake::new(1, true);
        let second = Fake::new(2, true);
        let launcher = FakeLauncher::new(vec![Ok(first.clone()), Ok(second.clone())], true);
        let healthy = launcher.healthy.clone();
        let mut timing = fast();
        timing.ready_budget = Duration::from_secs(5);
        let (cb, exited) = exits();
        let sup = Supervisor::new(launcher.clone(), timing, cb);
        sup.start().unwrap();
        healthy.store(false, Ordering::SeqCst); // the next start sits in Starting until we say so
        let a = {
            let sup = sup.clone();
            thread::spawn(move || sup.restart())
        };
        wait_until("restart A is starting", || sup.status() == Status::Starting);
        thread::sleep(Duration::from_millis(100));
        let b = {
            let sup = sup.clone();
            thread::spawn(move || sup.restart())
        };
        let get = {
            let sup = sup.clone();
            thread::spawn(move || sup.wait_base())
        };
        thread::sleep(Duration::from_millis(150));
        healthy.store(true, Ordering::SeqCst);
        let (a, b, get) = (a.join().unwrap(), b.join().unwrap(), get.join().unwrap());
        assert_eq!(a, Ok("http://127.0.0.1:41001".to_string()));
        assert_eq!(b, a, "the second restart returns the first one's outcome");
        assert_eq!(get, a, "get_api_base returns the newest backend's URL");
        assert_eq!(launcher.attempts.load(Ordering::SeqCst), 2, "one initial start and one restart, not two restarts");
        assert!(!second.terminated.load(Ordering::SeqCst) && second.try_wait().is_none(), "the new backend is still alive");
        thread::sleep(Duration::from_millis(150));
        assert!(exited.lock().unwrap().is_empty());
        // A restart after that one finished is a genuine new restart.
        launcher.spawns.lock().unwrap().push_back(Ok(Fake::new(3, true)));
        assert_eq!(sup.restart(), Ok("http://127.0.0.1:41002".to_string()));
        sup.shutdown();
    }

    #[test]
    fn status_is_exited_during_a_slow_shutdown() {
        let stubborn = Fake::new(1, false); // ignores EOF: the stop takes the whole grace period
        let launcher = FakeLauncher::new(vec![Ok(stubborn)], true);
        let mut timing = fast();
        timing.grace = Duration::from_millis(400);
        let sup = Supervisor::new(launcher, timing, exits().0);
        sup.start().unwrap();
        let stopper = {
            let sup = sup.clone();
            thread::spawn(move || sup.shutdown())
        };
        wait_until("shutdown reported", || sup.status() == Status::Exited);
        let end = Instant::now() + Duration::from_millis(250);
        let mut samples = 0;
        while Instant::now() < end {
            assert_eq!(sup.status(), Status::Exited, "never `starting` or `running` once shutdown began (sample {samples})");
            samples += 1;
            thread::sleep(Duration::from_millis(10));
        }
        stopper.join().unwrap();
        assert!(samples > 5);
    }
}
