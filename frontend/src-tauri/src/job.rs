//! A Windows job object with KILL_ON_JOB_CLOSE: every process assigned to it, and every process those start, dies when
//! the last handle to the job closes (that includes the app being killed, because the OS closes its handles).
//! The venv `python.exe` is a launcher that starts the real interpreter as its own child; the job catches that too.
//! Never kill by image name: the job and PIDs are the only ways this app ends processes.

#[cfg(windows)]
mod imp {
    use std::io;
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
        TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    use windows_sys::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};

    /// Owns the job handle; dropping it closes the handle, which kills whatever is still in the job.
    pub struct Job(HANDLE);

    // A job handle is a kernel object handle, usable from any thread.
    unsafe impl Send for Job {}
    unsafe impl Sync for Job {}

    impl Job {
        pub fn new() -> io::Result<Job> {
            // SAFETY: plain FFI calls with valid pointers to locals; the handle is closed on every error path.
            unsafe {
                let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                if handle.is_null() {
                    return Err(io::Error::last_os_error());
                }
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let ok = SetInformationJobObject(
                    handle,
                    JobObjectExtendedLimitInformation,
                    (&raw const info).cast(),
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                if ok == 0 {
                    let err = io::Error::last_os_error();
                    CloseHandle(handle);
                    return Err(err);
                }
                Ok(Job(handle))
            }
        }

        /// Puts the child (and from now on everything it starts) in the job.
        pub fn assign(&self, child: &std::process::Child) -> io::Result<()> {
            // SAFETY: both handles are valid for the call (the child handle lives as long as `child`).
            let ok = unsafe { AssignProcessToJobObject(self.0, child.as_raw_handle() as HANDLE) };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        /// Kills every process in the job now.
        pub fn terminate(&self) {
            // SAFETY: valid job handle; failure (nothing left to kill) is fine.
            unsafe {
                TerminateJobObject(self.0, 1);
            }
        }
    }

    impl Drop for Job {
        fn drop(&mut self) {
            // SAFETY: closing our own handle once. KILL_ON_JOB_CLOSE does the killing.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }

    /// Resumes the (only) thread of a process created with CREATE_SUSPENDED. Doing the job assignment while the
    /// process is suspended closes the race in which the launcher starts its child before it is in the job.
    pub fn resume_process(pid: u32) -> io::Result<()> {
        // SAFETY: a toolhelp snapshot of threads; entries are read only through the struct the API fills in.
        unsafe {
            let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            if snapshot == INVALID_HANDLE_VALUE {
                return Err(io::Error::last_os_error());
            }
            let mut entry: THREADENTRY32 = std::mem::zeroed();
            entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
            let mut resumed = false;
            let mut more = Thread32First(snapshot, &mut entry) != 0;
            while more {
                if entry.th32OwnerProcessID == pid {
                    let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if !thread.is_null() {
                        resumed |= ResumeThread(thread) != u32::MAX;
                        CloseHandle(thread);
                    }
                }
                more = Thread32Next(snapshot, &mut entry) != 0;
            }
            CloseHandle(snapshot);
            if resumed {
                Ok(())
            } else {
                Err(io::Error::other("could not resume the backend process"))
            }
        }
    }

    /// True while a process with this PID is running (by PID, never by name). Used by tests.
    #[cfg(test)]
    pub fn process_alive(pid: u32) -> bool {
        use windows_sys::Win32::Foundation::WAIT_TIMEOUT;
        use windows_sys::Win32::System::Threading::{OpenProcess, WaitForSingleObject, PROCESS_SYNCHRONIZE};
        // SAFETY: OpenProcess/WaitForSingleObject on a handle we own and close.
        unsafe {
            let handle = OpenProcess(PROCESS_SYNCHRONIZE, 0, pid);
            if handle.is_null() {
                return false;
            }
            let alive = WaitForSingleObject(handle, 0) == WAIT_TIMEOUT;
            CloseHandle(handle);
            alive
        }
    }
}

#[cfg(not(windows))]
mod imp {
    use std::io;

    /// No job objects off Windows: the stdin-EOF path is the only stop signal, and `terminate` is a no-op.
    pub struct Job;

    impl Job {
        pub fn new() -> io::Result<Job> {
            Ok(Job)
        }
        pub fn assign(&self, _child: &std::process::Child) -> io::Result<()> {
            Ok(())
        }
        pub fn terminate(&self) {}
    }

    pub fn resume_process(_pid: u32) -> io::Result<()> {
        Ok(())
    }
}

pub use imp::*;

#[cfg(all(test, windows))]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::os::windows::process::CommandExt;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    fn gone_within(pids: &[u32], limit: Duration) -> bool {
        let start = Instant::now();
        while start.elapsed() < limit {
            if pids.iter().all(|p| !process_alive(*p)) {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        pids.iter().all(|p| !process_alive(*p))
    }

    /// The real thing: a Python that starts a grandchild, both in a job; closing the job's handle kills both.
    #[test]
    fn closing_the_job_kills_the_child_and_its_grandchild() {
        let root = crate::test_support::repo_root();
        let python = crate::test_support::python(&root);
        let code = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); print(p.pid, flush=True); time.sleep(60)";
        let job = Job::new().unwrap();
        let mut child = Command::new(&python)
            .args(["-c", code])
            .stdout(Stdio::piped())
            .creation_flags(crate::CREATE_NO_WINDOW | crate::CREATE_SUSPENDED)
            .spawn()
            .unwrap();
        job.assign(&child).unwrap();
        resume_process(child.id()).unwrap();
        let mut line = String::new();
        BufReader::new(child.stdout.take().unwrap()).read_line(&mut line).unwrap();
        let grandchild: u32 = line.trim().parse().expect("the child prints its child's PID");
        let child_pid = child.id();
        assert!(process_alive(child_pid) && process_alive(grandchild));
        drop(job);
        assert!(gone_within(&[child_pid, grandchild], Duration::from_secs(2)), "both processes died with the job");
        let _ = child.wait();
    }

    #[test]
    fn terminate_kills_the_job_without_closing_it() {
        let root = crate::test_support::repo_root();
        let python = crate::test_support::python(&root);
        let job = Job::new().unwrap();
        let mut child = Command::new(&python)
            .args(["-c", "import time; time.sleep(60)"])
            .creation_flags(crate::CREATE_NO_WINDOW | crate::CREATE_SUSPENDED)
            .spawn()
            .unwrap();
        job.assign(&child).unwrap();
        resume_process(child.id()).unwrap();
        let pid = child.id();
        assert!(process_alive(pid));
        job.terminate();
        assert!(gone_within(&[pid], Duration::from_secs(2)));
        let _ = child.wait();
    }
}
