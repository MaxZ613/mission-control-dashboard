//! Stage 4 B5: jump to a Claude desktop session (docs/briefs/s4-b5-b6a-agents-page.md).
//!
//! The webview passes only a `desktop_id`. This side checks it against the store's own rule (`schema.DESKTOP_ID_RX`,
//! `local_` + 36 of `[0-9a-f-]`), feature-detects the `claude:` handler on every call (an app update moves the
//! version-pinned exe, so a cached answer could go stale), builds the one fixed link `claude://claude.ai/epitaxy/<desktop_id>`
//! here, and opens it through the opener plugin from the Rust side. No other scheme or path is ever opened, and the webview
//! gets no URL-opening permission it didn't have.
//!
//! The detect asks Windows the way it resolves a link itself (s4-open-link, 2026-11-22): `AssocQueryStringW` with
//! `ASSOCF_IS_PROTOCOL` for `claude`. B5 read only `HKCU\Software\Classes\claude\shell\open\command`, which a classic
//! (unpackaged) install writes but the MSIX-packaged Claude app does not: it registers `claude:` in its package manifest,
//! so Windows resolves it through an AppX ProgID that has no command line, only the app's AppUserModelID. On the user's
//! machine every Open button therefore fell back to "Copy session name" although the link worked. (B5's hand checks passed
//! because they ran inside that MSIX container, whose virtualised registry does show the HKCU key.) So, in order:
//! 1. a command line for the `open` verb: its exe must be an absolute path to a file that exists (a classic install),
//!    and not Windows' "How do you want to open this?" chooser (`OpenWith.exe`, named for a scheme with no app);
//! 2. no command line, but an app id: a packaged handler, present (there is no exe path to check; Windows activates the
//!    package by its id). A leftover `URL Protocol` key of an uninstalled app has no app id, so it does not count;
//! 3. no answer at all: B5's HKCU command read, with the same exe check, as a fallback.
//!
//! "Unsupported" still means no handler, a classic handler whose exe is gone, or the opener refused the link.
//!
//! The lookups, the file check and the opener are behind small traits, so the tests use fakes and never read the real
//! registry or open a real link. Everything here is read-only.

use std::path::{Path, PathBuf};

/// The link's fixed part (B0 report §4.5 and the user's test, 2026-11-17: it switches the desktop app to that session).
pub const LINK_PREFIX: &str = "claude://claude.ai/epitaxy/";
/// The scheme whose handler is asked for.
pub const SCHEME: &str = "claude";
/// The fallback: where a classic install writes the `claude:` handler's command (HKCU only: B0 found nothing in HKLM).
pub const HANDLER_KEY: &str = r"Software\Classes\claude\shell\open\command";
const ID_PREFIX: &str = "local_";
const ID_TAIL: usize = 36;
/// A registry value longer than this is not a command line we would trust (and bounds the read).
const MAX_COMMAND_BYTES: u32 = 8 * 1024;

/// What `open_desktop_session` answers. The webview shows "Copy session name" for `Unsupported`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpenResult {
    Opened,
    /// No handler, a classic handler's exe is gone, or the opener refused the link.
    Unsupported,
    /// The id failed the check: nothing was read or opened.
    Invalid,
}

impl OpenResult {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Opened => "opened",
            Self::Unsupported => "unsupported",
            Self::Invalid => "invalid",
        }
    }
}

/// `schema.DESKTOP_ID_RX` exactly: `^local_[0-9a-f-]{36}$` with Python's `fullmatch` (no trailing newline, lower-case).
pub fn valid_desktop_id(id: &str) -> bool {
    id.len() == ID_PREFIX.len() + ID_TAIL
        && id.starts_with(ID_PREFIX)
        && id.as_bytes()[ID_PREFIX.len()..].iter().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f' | b'-'))
}

/// The one link this app opens for a session, or None when the id fails the check.
pub fn session_link(id: &str) -> Option<String> {
    valid_desktop_id(id).then(|| format!("{LINK_PREFIX}{id}"))
}

/// What Windows' association lookup answers for `claude:`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Association {
    /// A classic handler: the command line Windows would run.
    Command(String),
    /// A packaged (MSIX/AppX) handler: no command line, only the app id Windows activates.
    Packaged,
}

/// The handler lookups, read-only.
pub trait Registry {
    /// How Windows resolves `claude:` (`AssocQueryStringW` with `ASSOCF_IS_PROTOCOL`), or None when it has no answer.
    fn association(&self) -> Option<Association>;
    /// The fallback: the default value of `HANDLER_KEY` under HKCU, if there is one.
    fn handler_command(&self) -> Option<String>;
}

/// Opens a link the OS way; true when the OS took it.
pub trait LinkOpener {
    fn open(&self, link: &str) -> bool;
}

/// The exe a handler command names: the quoted first token (`"C:\...\claude.exe" -- "%1"`), else the text up to the
/// first space. None for an empty or unterminated command.
pub fn handler_exe(command: &str) -> Option<PathBuf> {
    let command = command.trim_start();
    let exe = if let Some(rest) = command.strip_prefix('"') {
        &rest[..rest.find('"')?]
    } else {
        command.split(' ').next().unwrap_or("")
    };
    (!exe.is_empty()).then(|| PathBuf::from(exe))
}

/// The "How do you want to open this?" chooser Windows names for a scheme with no app (ProgID `Undecided`, e.g. `tel`).
const CHOOSER_EXE: &str = "openwith.exe";

/// A command line whose exe is an absolute path to a file that exists, and is not the app chooser (review R2: the
/// chooser exists on every machine, so a scheme with no real app would otherwise pass).
fn command_runs(command: &str, exists: &dyn Fn(&Path) -> bool) -> bool {
    handler_exe(command).is_some_and(|exe| {
        let chooser = exe.file_name().and_then(|n| n.to_str()).is_some_and(|n| n.eq_ignore_ascii_case(CHOOSER_EXE));
        exe.is_absolute() && !chooser && exists(&exe)
    })
}

/// The feature detect (the module comment's three steps): the association's command with its exe check, else a
/// packaged handler, else the HKCU command with its exe check. The fallback is read only when the association has no
/// answer: a classic answer whose exe is gone is what Windows would run, so another value can't rescue it.
pub fn handler_present(registry: &dyn Registry, exists: &dyn Fn(&Path) -> bool) -> bool {
    match registry.association() {
        Some(Association::Command(command)) => command_runs(&command, exists),
        Some(Association::Packaged) => true,
        None => registry.handler_command().is_some_and(|command| command_runs(&command, exists)),
    }
}

/// The whole command: check the id, detect the handler, build the link, open it.
pub fn open_session(
    id: &str,
    registry: &dyn Registry,
    exists: &dyn Fn(&Path) -> bool,
    opener: &dyn LinkOpener,
) -> OpenResult {
    let Some(link) = session_link(id) else {
        return OpenResult::Invalid;
    };
    if !handler_present(registry, exists) {
        return OpenResult::Unsupported;
    }
    if opener.open(&link) {
        OpenResult::Opened
    } else {
        OpenResult::Unsupported
    }
}

/// The real lookups: `AssocQueryStringW` for the association; `RegGetValueW` on HKCU for the fallback, REG_SZ (an
/// REG_EXPAND_SZ value is expanded by the call). Read-only.
pub struct SystemRegistry;

/// One `AssocQueryStringW` answer for `scheme` (as a protocol) and `verb`, or None when it fails, is blank or would not
/// fit.
#[cfg(windows)]
fn assoc_query(scheme: &str, what: windows_sys::Win32::UI::Shell::ASSOCSTR, verb: Option<&str>) -> Option<String> {
    use windows_sys::Win32::UI::Shell::{AssocQueryStringW, ASSOCF_IS_PROTOCOL, ASSOCF_NOTRUNCATE};
    let scheme: Vec<u16> = scheme.encode_utf16().chain(Some(0)).collect();
    let verb: Option<Vec<u16>> = verb.map(|v| v.encode_utf16().chain(Some(0)).collect());
    let mut buffer = vec![0u16; (MAX_COMMAND_BYTES / 2) as usize];
    let mut chars = buffer.len() as u32;
    // SAFETY: `scheme` and `verb` (when given) are NUL-terminated and outlive the call, a null extra is allowed, and
    // `buffer` holds `chars` UTF-16 units. With ASSOCF_NOTRUNCATE a longer answer fails (E_POINTER) instead of being cut.
    let status = unsafe {
        AssocQueryStringW(
            ASSOCF_IS_PROTOCOL | ASSOCF_NOTRUNCATE,
            what,
            scheme.as_ptr(),
            verb.as_ref().map_or(std::ptr::null(), |v| v.as_ptr()),
            buffer.as_mut_ptr(),
            &mut chars,
        )
    };
    if status != 0 {
        return None; // S_FALSE (a size only), no association (0x80070483), not found, or too long
    }
    let chars = (chars as usize).min(buffer.len());
    let end = buffer[..chars].iter().position(|&c| c == 0).unwrap_or(chars);
    let text = String::from_utf16(&buffer[..end]).ok()?;
    (!text.trim().is_empty()).then_some(text)
}

/// How Windows resolves `scheme`. Production asks only for `SCHEME`; the manual test also asks for other schemes.
#[cfg(windows)]
fn association_for(scheme: &str) -> Option<Association> {
    use windows_sys::Win32::UI::Shell::{ASSOCSTR_APPID, ASSOCSTR_COMMAND};
    // The command needs the verb: with a null one, `ASSOCSTR_COMMAND` fails for protocols even when a classic handler
    // has `shell\open\command` (review R1: `http` → Brave only with "open").
    if let Some(command) = assoc_query(scheme, ASSOCSTR_COMMAND, Some("open")) {
        return Some(Association::Command(command));
    }
    // A packaged handler's ProgID (`AppX...`) has no command, but Windows names the app it activates. The ProgID alone
    // is not enough: for a leftover key of an uninstalled app it answers the scheme's own name, with no app id.
    assoc_query(scheme, ASSOCSTR_APPID, None).map(|_| Association::Packaged)
}

#[cfg(windows)]
impl Registry for SystemRegistry {
    fn association(&self) -> Option<Association> {
        association_for(SCHEME)
    }

    fn handler_command(&self) -> Option<String> {
        use windows_sys::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_SZ};
        let key: Vec<u16> = HANDLER_KEY.encode_utf16().chain(Some(0)).collect();
        let mut buffer = vec![0u16; (MAX_COMMAND_BYTES / 2) as usize];
        let mut size = MAX_COMMAND_BYTES;
        // SAFETY: `key` is NUL-terminated, a null value name is the default value, and `buffer` holds `size` bytes.
        let status = unsafe {
            RegGetValueW(
                HKEY_CURRENT_USER,
                key.as_ptr(),
                std::ptr::null(),
                RRF_RT_REG_SZ,
                std::ptr::null_mut(),
                buffer.as_mut_ptr().cast(),
                &mut size,
            )
        };
        if status != 0 {
            return None; // missing, not a string, or longer than MAX_COMMAND_BYTES
        }
        let chars = (size as usize / 2).min(buffer.len());
        let end = buffer[..chars].iter().position(|&c| c == 0).unwrap_or(chars);
        String::from_utf16(&buffer[..end]).ok()
    }
}

#[cfg(not(windows))]
impl Registry for SystemRegistry {
    fn association(&self) -> Option<Association> {
        None
    }

    fn handler_command(&self) -> Option<String> {
        None // the desktop app's handler is a Windows registry entry; elsewhere the button offers "Copy session name"
    }
}

/// The real opener: the opener plugin, called from Rust (its Rust API has no scope; the webview's capability is unchanged).
pub struct PluginOpener<R: tauri::Runtime>(pub tauri::AppHandle<R>);

impl<R: tauri::Runtime> LinkOpener for PluginOpener<R> {
    fn open(&self, link: &str) -> bool {
        use tauri_plugin_opener::OpenerExt;
        self.0.opener().open_url(link, None::<&str>).is_ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    const GOOD: &str = "local_0a1b2c3d-0000-4000-8000-00000000abcd";
    const EXE: &str = r"C:\Program Files\WindowsApps\Claude_5.11492.2.0_x64__pzs8sxrjxfjjc\app\claude.exe";

    /// The association's answer, the HKCU fallback's value, and how many times each was read.
    struct FakeRegistry {
        association: Option<Association>,
        fallback: Option<String>,
        association_reads: RefCell<u32>,
        fallback_reads: RefCell<u32>,
    }
    impl FakeRegistry {
        fn new(association: Option<Association>, fallback: Option<&str>) -> Self {
            Self {
                association,
                fallback: fallback.map(str::to_string),
                association_reads: RefCell::new(0),
                fallback_reads: RefCell::new(0),
            }
        }
        /// No association answer; only B5's HKCU value.
        fn with(command: Option<&str>) -> Self {
            Self::new(None, command)
        }
        fn reads(&self) -> u32 {
            *self.association_reads.borrow() + *self.fallback_reads.borrow()
        }
    }
    impl Registry for FakeRegistry {
        fn association(&self) -> Option<Association> {
            *self.association_reads.borrow_mut() += 1;
            self.association.clone()
        }
        fn handler_command(&self) -> Option<String> {
            *self.fallback_reads.borrow_mut() += 1;
            self.fallback.clone()
        }
    }

    fn classic_command() -> String {
        format!("\"{EXE}\" -- \"%1\"")
    }

    /// The user's machine: the MSIX app answers through an AppX ProgID with an app id and no command; no HKCU key.
    fn packaged() -> FakeRegistry {
        FakeRegistry::new(Some(Association::Packaged), None)
    }

    fn never_checked(path: &Path) -> bool {
        panic!("a packaged handler has no exe to check, yet {path:?} was checked")
    }

    struct FakeOpener {
        opened: RefCell<Vec<String>>,
        accept: bool,
    }
    impl FakeOpener {
        fn new(accept: bool) -> Self {
            Self { opened: RefCell::new(Vec::new()), accept }
        }
    }
    impl LinkOpener for FakeOpener {
        fn open(&self, link: &str) -> bool {
            self.opened.borrow_mut().push(link.to_string());
            self.accept
        }
    }

    /// A classic install: the association answers a command line (the HKCU fallback is never needed).
    fn handler() -> FakeRegistry {
        FakeRegistry::new(Some(Association::Command(classic_command())), None)
    }

    #[test]
    fn a_good_id_builds_the_one_fixed_link() {
        assert!(valid_desktop_id(GOOD));
        assert_eq!(session_link(GOOD).as_deref(), Some("claude://claude.ai/epitaxy/local_0a1b2c3d-0000-4000-8000-00000000abcd"));
        // the rule is the store's: 36 of [0-9a-f-] after local_ (not a stricter UUID shape)
        assert!(valid_desktop_id(&format!("local_{}", "-".repeat(36))));
    }

    #[test]
    fn every_bad_shape_is_refused() {
        let long = format!("local_{}", "a".repeat(5000));
        let bad = [
            "",
            "local_",
            "local_x",
            "local_0a1b2c3d-0000-4000-8000-00000000abc",   // 35
            "local_0a1b2c3d-0000-4000-8000-00000000abcde", // 37
            "local_0A1B2C3D-0000-4000-8000-00000000ABCD",  // upper case
            "LOCAL_0a1b2c3d-0000-4000-8000-00000000abcd",
            "local_0a1b2c3d-0000-4000-8000-00000000abcd\n",
            " local_0a1b2c3d-0000-4000-8000-00000000abcd",
            "local_../../../../../../../../windows/system32",
            "local_0a1b2c3d-0000-4000-8000-0000000/abcd",
            "local_0a1b2c3d-0000-4000-8000-0000000%2e%2e",
            "https://example.com/local_0a1b2c3d-0000-4000-8000-00000000abcd",
            "claude://claude.ai/epitaxy/local_0a1b2c3d-0000-4000-8000-00000000abcd",
            "0a1b2c3d-0000-4000-8000-00000000abcd",
            "..",
            "local_0a1b2c3d-0000-4000-8000-00000000ab\u{e9}", // a non-ASCII char of the same byte length budget
            long.as_str(),
        ];
        for id in bad {
            assert!(!valid_desktop_id(id), "{id:?}");
            assert_eq!(session_link(id), None, "{id:?}");
        }
    }

    #[test]
    fn a_bad_id_never_reaches_the_registry_or_the_opener() {
        let opener = FakeOpener::new(true);
        // every kind of handler, including the fallback-only one, so neither lookup is reached
        for registry in [handler(), packaged(), FakeRegistry::with(Some(&classic_command()))] {
            for id in ["local_x", "https://example.com", "..", "local_0a1b2c3d-0000-4000-8000-00000000abcd/x"] {
                assert_eq!(open_session(id, &registry, &|_| true, &opener), OpenResult::Invalid);
            }
            assert_eq!(registry.reads(), 0);
        }
        assert!(opener.opened.borrow().is_empty());
    }

    #[test]
    fn a_packaged_handler_with_no_exe_path_is_present_and_the_one_link_is_opened() {
        let registry = packaged();
        let opener = FakeOpener::new(true);
        assert!(handler_present(&registry, &never_checked));
        assert_eq!(open_session(GOOD, &registry, &never_checked, &opener), OpenResult::Opened);
        assert_eq!(*opener.opened.borrow(), vec![format!("{LINK_PREFIX}{GOOD}")]);
        assert_eq!(*registry.fallback_reads.borrow(), 0, "the HKCU key is absent for an MSIX app and was not needed");
        // ...and the opener refusing the link is still unsupported for a packaged handler
        assert_eq!(open_session(GOOD, &packaged(), &never_checked, &FakeOpener::new(false)), OpenResult::Unsupported);
    }

    #[test]
    fn a_classic_answer_whose_exe_is_missing_or_relative_is_unsupported_and_the_fallback_cannot_rescue_it() {
        let opener = FakeOpener::new(true);
        // the association names a command Windows would run, its exe is gone; a (stale) HKCU value doesn't change that
        let moved = FakeRegistry::new(Some(Association::Command(classic_command())), Some(r#""C:\Other\claude.exe" "%1""#));
        assert_eq!(open_session(GOOD, &moved, &|p| p != Path::new(EXE), &opener), OpenResult::Unsupported);
        assert_eq!(*moved.fallback_reads.borrow(), 0);
        let relative = FakeRegistry::new(Some(Association::Command("claude.exe -- \"%1\"".into())), None);
        assert_eq!(open_session(GOOD, &relative, &|_| true, &opener), OpenResult::Unsupported);
        assert!(opener.opened.borrow().is_empty());
    }

    #[test]
    fn the_app_chooser_is_no_handler_even_though_its_exe_exists() {
        // what Windows answers for a scheme with no app (`tel` on the reviewer's machine: ProgID `Undecided`)
        let opener = FakeOpener::new(true);
        for chooser in [r#"C:\windows\system32\OpenWith.exe "%1""#, r"C:\Windows\System32\OPENWITH.EXE %1"] {
            let association = FakeRegistry::new(Some(Association::Command(chooser.into())), None);
            assert_eq!(open_session(GOOD, &association, &|_| true, &opener), OpenResult::Unsupported, "{chooser}");
            let fallback = FakeRegistry::with(Some(chooser));
            assert_eq!(open_session(GOOD, &fallback, &|_| true, &opener), OpenResult::Unsupported, "{chooser}");
        }
        assert!(opener.opened.borrow().is_empty());
        // a real app whose name merely contains the word is still a handler
        assert!(handler_present(&FakeRegistry::with(Some(r#""C:\Apps\NotOpenWith.exe" "%1""#)), &|_| true));
    }

    #[test]
    fn no_answer_from_the_association_or_the_fallback_is_unsupported() {
        let registry = FakeRegistry::new(None, None);
        let opener = FakeOpener::new(true);
        assert_eq!(open_session(GOOD, &registry, &|_| true, &opener), OpenResult::Unsupported);
        assert_eq!((*registry.association_reads.borrow(), *registry.fallback_reads.borrow()), (1, 1));
        assert!(opener.opened.borrow().is_empty());
    }

    #[test]
    fn the_hkcu_fallback_still_works_when_the_association_has_no_answer() {
        let opener = FakeOpener::new(true);
        let registry = FakeRegistry::with(Some(&classic_command()));
        let checked = RefCell::new(Vec::new());
        let exists = |p: &Path| {
            checked.borrow_mut().push(p.to_path_buf());
            true
        };
        assert_eq!(open_session(GOOD, &registry, &exists, &opener), OpenResult::Opened);
        assert_eq!(*checked.borrow(), vec![PathBuf::from(EXE)]);
        assert_eq!(*opener.opened.borrow(), vec![format!("{LINK_PREFIX}{GOOD}")]);
        // the fallback keeps B5's exe check
        assert_eq!(open_session(GOOD, &FakeRegistry::with(Some(&classic_command())), &|_| false, &opener), OpenResult::Unsupported);
        assert_eq!(opener.opened.borrow().len(), 1);
    }

    #[test]
    fn with_a_handler_whose_exe_exists_the_link_is_opened_and_nothing_else() {
        let registry = handler();
        let opener = FakeOpener::new(true);
        let checked = RefCell::new(Vec::new());
        let exists = |p: &Path| {
            checked.borrow_mut().push(p.to_path_buf());
            true
        };
        assert_eq!(open_session(GOOD, &registry, &exists, &opener), OpenResult::Opened);
        assert_eq!(*opener.opened.borrow(), vec![format!("{LINK_PREFIX}{GOOD}")]);
        assert_eq!(*checked.borrow(), vec![PathBuf::from(EXE)]);
    }

    #[test]
    fn no_handler_or_a_moved_exe_is_unsupported_and_opens_nothing() {
        let opener = FakeOpener::new(true);
        assert_eq!(open_session(GOOD, &FakeRegistry::with(None), &|_| true, &opener), OpenResult::Unsupported);
        // an app update moved the version-pinned exe: the key is still there, the file is not
        assert_eq!(open_session(GOOD, &handler(), &|_| false, &opener), OpenResult::Unsupported);
        assert!(opener.opened.borrow().is_empty());
    }

    #[test]
    fn the_detect_is_made_on_every_call_so_a_handler_that_comes_back_is_used() {
        let registry = handler();
        let opener = FakeOpener::new(true);
        let present = RefCell::new(false);
        let exists = |_: &Path| *present.borrow();
        assert_eq!(open_session(GOOD, &registry, &exists, &opener), OpenResult::Unsupported);
        *present.borrow_mut() = true;
        assert_eq!(open_session(GOOD, &registry, &exists, &opener), OpenResult::Opened);
        assert_eq!(*registry.association_reads.borrow(), 2);
    }

    #[test]
    fn an_opener_that_refuses_the_link_is_unsupported() {
        assert_eq!(open_session(GOOD, &handler(), &|_| true, &FakeOpener::new(false)), OpenResult::Unsupported);
    }

    #[test]
    fn the_handler_exe_is_read_from_quoted_and_bare_commands_and_must_be_absolute() {
        assert_eq!(handler_exe(&format!("\"{EXE}\" -- \"%1\"")), Some(PathBuf::from(EXE)));
        assert_eq!(handler_exe(r"C:\Apps\claude.exe %1"), Some(PathBuf::from(r"C:\Apps\claude.exe")));
        assert_eq!(handler_exe("  \"C:\\a b\\c.exe\""), Some(PathBuf::from(r"C:\a b\c.exe")));
        for broken in ["", "   ", "\"", "\"C:\\unterminated.exe", "\"\" %1"] {
            assert_eq!(handler_exe(broken), None, "{broken:?}");
        }
        let relative = FakeRegistry::with(Some("claude.exe -- \"%1\""));
        assert!(!handler_present(&relative, &|_| true));
        let empty = FakeRegistry::with(Some(""));
        assert!(!handler_present(&empty, &|_| true));
    }

    #[test]
    fn the_results_have_the_words_the_webview_expects() {
        assert_eq!(OpenResult::Opened.as_str(), "opened");
        assert_eq!(OpenResult::Unsupported.as_str(), "unsupported");
        assert_eq!(OpenResult::Invalid.as_str(), "invalid");
    }

    /// Manual, read-only: the real lookups and the real exe check on this machine (never opens anything). Run from an MSIX
    /// app's terminal, the HKCU answer is the container's virtualised view, not what the installed dashboard sees.
    /// `cargo test -- --ignored the_real_handler_is_detected_on_this_machine --nocapture`
    #[test]
    #[ignore]
    fn the_real_handler_is_detected_on_this_machine() {
        let association = SystemRegistry.association();
        let fallback = SystemRegistry.handler_command().is_some();
        let present = handler_present(&SystemRegistry, &|path| path.is_file());
        println!("association: {association:?}; HKCU key: {fallback}; claude:// handler present: {present}");
    }

    /// Manual, read-only: the real association lookup for other schemes, to see the mapping (verb, query order) answer
    /// as expected: a classic browser gives a command, a made-up scheme nothing, a no-app scheme the chooser (rejected by
    /// the exe check). `cargo test -- --ignored the_real_association_mapping --nocapture`
    #[cfg(windows)]
    #[test]
    #[ignore]
    fn the_real_association_mapping_for_other_schemes() {
        for scheme in ["http", "mailto", "tel", "bingmaps", "zzznotascheme"] {
            let association = association_for(scheme);
            let counts = match &association {
                Some(Association::Command(command)) => command_runs(command, &|path| path.is_file()),
                Some(Association::Packaged) => true,
                None => false,
            };
            println!("{scheme}: {association:?} -> counts as a handler: {counts}");
        }
    }
}
