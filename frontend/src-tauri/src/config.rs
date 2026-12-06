//! Where the backend lives and how to start it: project root, Python, which server, dev origins.
//! Everything that touches the OS (environment, file system, git) is passed in, so each branch is unit-testable.

use std::path::{Path, PathBuf};

/// Which backend script the sidecar runs (`DASHBOARD_BACKEND`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Backend {
    /// `server.py`
    Server,
    /// `tools/demo_server.py` (fake data; used by every test)
    Demo,
}

impl Backend {
    /// The script, relative to the project root.
    pub fn script(self) -> &'static str {
        match self {
            Backend::Server => "server.py",
            Backend::Demo => "tools/demo_server.py",
        }
    }
}

/// `DASHBOARD_BACKEND`: unset or empty → the real server, `demo` → the demo server, anything else is an error.
/// `honour` is false in release builds (neither `tauri dev` nor a debug build): they ignore the variable entirely and
/// always run `server.py`, so an installed app can never quietly serve fake data.
pub fn parse_backend(value: Option<&str>, honour: bool) -> Result<Backend, String> {
    if !honour {
        return Ok(Backend::Server);
    }
    match value {
        None | Some("") => Ok(Backend::Server),
        Some("demo") => Ok(Backend::Demo),
        Some(_) => Err("unknown DASHBOARD_BACKEND".to_string()),
    }
}

/// A project folder has `server.py` next to a `core/` folder.
pub fn is_project_root(dir: &Path) -> bool {
    dir.join("server.py").is_file() && dir.join("core").is_dir()
}

/// The project root. Order: `DASHBOARD_ROOT`; in debug builds the repo the app was built from (`manifest_dir` is
/// `<repo>/frontend/src-tauri`); otherwise walk up from the executable's folder.
pub fn resolve_root(
    env_root: Option<&str>,
    debug: bool,
    manifest_dir: &Path,
    exe_dir: Option<&Path>,
    is_root: &dyn Fn(&Path) -> bool,
) -> Result<PathBuf, String> {
    const NOT_FOUND: &str = "project folder not found";
    if let Some(root) = env_root.filter(|r| !r.is_empty()) {
        let root = PathBuf::from(root);
        return if is_root(&root) { Ok(root) } else { Err(NOT_FOUND.to_string()) };
    }
    if debug {
        let repo = manifest_dir.parent().and_then(Path::parent);
        if let Some(repo) = repo.filter(|r| is_root(r)) {
            return Ok(repo.to_path_buf());
        }
    }
    let mut dir = exe_dir;
    while let Some(candidate) = dir {
        if is_root(candidate) {
            return Ok(candidate.to_path_buf());
        }
        dir = candidate.parent();
    }
    Err(NOT_FOUND.to_string())
}

fn venv_python(root: &Path) -> PathBuf {
    root.join(".venv").join("Scripts").join("python.exe")
}

/// The project's Python (mirrors `scripts/lib.mjs`): `DASHBOARD_PYTHON`, this checkout's `.venv`, the main checkout's
/// `.venv` (what makes it work inside a worktree). An override that points at nothing is an error too.
pub fn find_python(
    env_python: Option<&str>,
    root: &Path,
    exists: &dyn Fn(&Path) -> bool,
    common_checkout: &dyn Fn(&Path) -> Option<PathBuf>,
) -> Result<PathBuf, String> {
    if let Some(over) = env_python.filter(|p| !p.is_empty()) {
        let over = PathBuf::from(over);
        return if exists(&over) {
            Ok(over)
        } else {
            Err(format!("python not found: expected {}", over.display()))
        };
    }
    let own = venv_python(root);
    if exists(&own) {
        return Ok(own);
    }
    if let Some(main) = common_checkout(root) {
        let candidate = venv_python(&main);
        if exists(&candidate) {
            return Ok(candidate);
        }
    }
    Err(format!("python not found: expected {}", own.display()))
}

/// The main checkout's folder from `git rev-parse --git-common-dir` (its parent), or None when git cannot say.
pub fn git_common_checkout(root: &Path) -> Option<PathBuf> {
    let mut command = std::process::Command::new("git");
    command
        .args(["rev-parse", "--git-common-dir"])
        .current_dir(root)
        .stdin(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(crate::CREATE_NO_WINDOW);
    }
    let out = command.output().ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8(out.stdout).ok()?;
    let common = root.join(text.trim());
    common.parent().map(Path::to_path_buf)
}

/// `DASHBOARD_DEV_ORIGINS` for a `devUrl`: both loopback spellings of its port. None in release builds (a release
/// build never trusts a dev server) and for a `devUrl` that is not a plain `http://host:port` loopback URL.
pub fn dev_origins(dev_url: Option<&str>, debug: bool) -> Option<String> {
    if !debug {
        return None;
    }
    let rest = dev_url?.strip_prefix("http://")?;
    let authority = rest.split(['/', '?', '#']).next()?;
    let (host, port) = authority.rsplit_once(':')?;
    if !matches!(host, "localhost" | "127.0.0.1") {
        return None;
    }
    let port: u16 = port.parse().ok().filter(|p| *p != 0)?;
    Some(format!("http://127.0.0.1:{port},http://localhost:{port}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(s: &str) -> PathBuf {
        PathBuf::from(s)
    }

    #[test]
    fn backend_parsing() {
        assert_eq!(parse_backend(None, true), Ok(Backend::Server));
        assert_eq!(parse_backend(Some(""), true), Ok(Backend::Server));
        assert_eq!(parse_backend(Some("demo"), true), Ok(Backend::Demo));
        assert_eq!(parse_backend(Some("Demo"), true), Err("unknown DASHBOARD_BACKEND".to_string()));
        assert_eq!(parse_backend(Some("fake"), true), Err("unknown DASHBOARD_BACKEND".to_string()));
        assert_eq!(Backend::Server.script(), "server.py");
        assert_eq!(Backend::Demo.script(), "tools/demo_server.py");
    }

    #[test]
    fn release_builds_ignore_dashboard_backend() {
        for value in [None, Some(""), Some("demo"), Some("fake")] {
            assert_eq!(parse_backend(value, false), Ok(Backend::Server), "{value:?}");
        }
    }

    #[test]
    fn root_from_env_wins_and_must_be_a_project() {
        let roots = [p("/env/root"), p("/repo")];
        let is_root = |d: &Path| roots.iter().any(|r| r == d);
        let manifest = p("/repo/frontend/src-tauri");
        assert_eq!(resolve_root(Some("/env/root"), true, &manifest, None, &is_root), Ok(p("/env/root")));
        // An env root that is not a project is an error: it does not fall through to the other branches.
        assert_eq!(
            resolve_root(Some("/elsewhere"), true, &manifest, None, &is_root),
            Err("project folder not found".to_string())
        );
        // An empty variable counts as unset.
        assert_eq!(resolve_root(Some(""), true, &manifest, None, &is_root), Ok(p("/repo")));
    }

    #[test]
    fn root_in_debug_is_the_repo_the_app_was_built_from() {
        let is_root = |d: &Path| d == Path::new("/repo");
        let manifest = p("/repo/frontend/src-tauri");
        assert_eq!(resolve_root(None, true, &manifest, None, &is_root), Ok(p("/repo")));
        // In debug a missing repo falls back to the executable's ancestors, then fails.
        let gone = |_: &Path| false;
        assert_eq!(resolve_root(None, true, &manifest, Some(Path::new("/x")), &gone), Err("project folder not found".to_string()));
    }

    #[test]
    fn root_in_release_walks_up_from_the_executable() {
        let is_root = |d: &Path| d == Path::new("/install/app");
        let manifest = p("/repo/frontend/src-tauri");
        let exe = p("/install/app/bin/deep");
        assert_eq!(resolve_root(None, false, &manifest, Some(&exe), &is_root), Ok(p("/install/app")));
        // The build-time repo is ignored in release, even if it exists.
        let only_repo = |d: &Path| d == Path::new("/repo");
        assert_eq!(resolve_root(None, false, &manifest, Some(&exe), &only_repo), Err("project folder not found".to_string()));
        assert_eq!(resolve_root(None, false, &manifest, None, &is_root), Err("project folder not found".to_string()));
    }

    #[test]
    fn python_lookup_order() {
        let root = p("/repo");
        let own = venv_python(&root);
        let main = venv_python(Path::new("/main"));
        let no_git = |_: &Path| None;
        let git = |_: &Path| Some(p("/main"));

        // 1. DASHBOARD_PYTHON beats everything, when it exists.
        let all = |_: &Path| true;
        assert_eq!(find_python(Some("/custom/py"), &root, &all, &git), Ok(p("/custom/py")));
        // An override that does not exist is an error naming it (it does not fall back).
        let none = |_: &Path| false;
        assert_eq!(
            find_python(Some("/custom/py"), &root, &none, &git),
            Err(format!("python not found: expected {}", p("/custom/py").display()))
        );
        // 2. this checkout's .venv
        let has_own = |q: &Path| q == own;
        assert_eq!(find_python(None, &root, &has_own, &git), Ok(own.clone()));
        // 3. the main checkout's .venv
        let has_main = |q: &Path| q == main;
        assert_eq!(find_python(None, &root, &has_main, &git), Ok(main.clone()));
        // Empty override counts as unset.
        assert_eq!(find_python(Some(""), &root, &has_main, &git), Ok(main.clone()));
        // Nothing found, with or without git: the error names this checkout's expected path.
        let expected = format!("python not found: expected {}", own.display());
        assert_eq!(find_python(None, &root, &none, &git), Err(expected.clone()));
        assert_eq!(find_python(None, &root, &has_main, &no_git), Err(expected));
    }

    #[test]
    fn dev_origins_from_dev_url() {
        let both = |port: u16| Some(format!("http://127.0.0.1:{port},http://localhost:{port}"));
        assert_eq!(dev_origins(Some("http://127.0.0.1:5177"), true), both(5177));
        assert_eq!(dev_origins(Some("http://localhost:5173/"), true), both(5173));
        assert_eq!(dev_origins(Some("http://127.0.0.1:5173/some/path?x=1"), true), both(5173));
        // Not loopback, not http, no port, port 0 or junk: no origins.
        for bad in ["http://example.com:5173", "https://127.0.0.1:5173", "http://127.0.0.1", "http://127.0.0.1:0", "http://127.0.0.1:99999", "nonsense", ""] {
            assert_eq!(dev_origins(Some(bad), true), None, "{bad}");
        }
        assert_eq!(dev_origins(None, true), None);
    }

    #[test]
    fn release_builds_never_set_dev_origins() {
        assert_eq!(dev_origins(Some("http://127.0.0.1:5173"), false), None);
        assert_eq!(dev_origins(Some("http://localhost:5177"), false), None);
    }
}
