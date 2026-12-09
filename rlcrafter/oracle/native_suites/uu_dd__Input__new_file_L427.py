"""Supplemental cases for uu_dd::Input::new_file."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 14843
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{Read, Seek, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::MetadataExt;
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;

const FAILED_TO_OPEN: &str = "dd-error-failed-to-open";
const KERNEL_O_LARGEFILE: i32 = 0o100000;
const CONTENT: &[u8] = b"0123456789";

fn settings_with(skip: u64, ibs: usize, iflags: IFlags) -> Settings {
    Settings { skip, ibs, iflags, ..Settings::default() }
}

fn opened<'a>(result: ::uucore::error::UResult<Input<'a>>, label: &str) -> Input<'a> {
    match result {
        Ok(input) => input,
        Err(error) => ::std::panic!("{label}: new_file failed: {error}"),
    }
}

fn refused(result: ::uucore::error::UResult<Input<'_>>, label: &str) -> Box<dyn ::uucore::error::UError> {
    match result {
        Ok(_) => ::std::panic!("{label}: new_file returned Ok"),
        Err(error) => error,
    }
}

fn source_file<'s>(input: &'s mut Input<'_>, label: &str) -> &'s mut File {
    match &mut input.src {
        Source::File(file) => file,
        _ => ::std::panic!("{label}: the source is not Source::File"),
    }
}

fn status_flags(file: &File) -> i32 {
    let value = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFL) };
    ::std::assert!(value >= 0, "fcntl F_GETFL");
    value & !KERNEL_O_LARGEFILE
}

fn descriptor_flags(file: &File) -> i32 {
    let value = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFD) };
    ::std::assert!(value >= 0, "fcntl F_GETFD");
    value
}

fn identity(metadata: &::std::fs::Metadata) -> (u64, u64) {
    (metadata.dev(), metadata.ino())
}

fn rest(file: &mut File) -> Vec<u8> {
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).unwrap();
    bytes
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

/// Expects new_file to fail with the failed-to-open context, exit code 1 and no descriptor left open.
fn assert_refused(path: &Path, settings: &Settings, strerror: &str, label: &str) {
    let descriptors = open_fd_count();
    let error = refused(Input::new_file(path, settings), label);
    ::std::assert_eq!(error.to_string(), ::std::format!("{FAILED_TO_OPEN}: {strerror}"), "{label}: error text");
    ::std::assert_eq!(error.code(), 1, "{label}: exit code");
    ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the call");
}

/// A path of at least `minimum` bytes: `base` followed by "/d" components.
fn padded_path(base: &Path, minimum: usize) -> PathBuf {
    let mut path = base.as_os_str().to_os_string();
    while path.len() < minimum {
        path.push("/d");
    }
    PathBuf::from(path)
}

struct CwdGuard(PathBuf);

impl CwdGuard {
    fn enter(dir: &Path) -> Self {
        let previous = ::std::env::current_dir().unwrap();
        ::std::env::set_current_dir(dir).unwrap();
        Self(previous)
    }
}

impl Drop for CwdGuard {
    fn drop(&mut self) {
        let _ = ::std::env::set_current_dir(&self.0);
    }
}

struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: &str) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::set_var(key, value) };
        Self { key, previous }
    }
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        match self.previous.take() {
            Some(value) => unsafe { ::std::env::set_var(self.key, value) },
            None => unsafe { ::std::env::remove_var(self.key) },
        }
    }
}
'''
CASES = {
    'named_file_opens_read_only_cloexec_at_offset_zero': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("input");
    ::std::fs::write(&path, CONTENT).unwrap();
    let settings = settings_with(0, 4, IFlags::default());
    let descriptors = open_fd_count();
    let mut input = opened(Input::new_file(&path, &settings), "regular file");
    ::std::assert!(::std::ptr::eq(input.settings, &settings), "the input keeps the given settings");
    ::std::assert_eq!(open_fd_count(), descriptors + 1, "descriptors while the input is open");
    let file = source_file(&mut input, "regular file");
    ::std::assert_eq!(status_flags(file), ::libc::O_RDONLY, "F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(descriptor_flags(file), ::libc::FD_CLOEXEC, "F_GETFD");
    ::std::assert_eq!(identity(&file.metadata().unwrap()), identity(&::std::fs::metadata(&path).unwrap()),
        "opened file identity");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "offset");
    ::std::assert_eq!(file.write(b"x").map_err(|error| error.raw_os_error()).err(), Some(Some(::libc::EBADF)),
        "write on the handle");
    ::std::assert_eq!(rest(file), CONTENT, "bytes read");
    ::std::mem::drop(input);
    ::std::assert_eq!(open_fd_count(), descriptors, "descriptors after the input is dropped");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), CONTENT, "file bytes");
    ''',
    'skip_moves_the_offset_by_bytes_whatever_the_ibs': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("input");
    ::std::fs::write(&path, CONTENT).unwrap();
    for (skip, ibs) in [(1, 512), (3, 1), (4, 3), (7, 7), (9, 2), (10, 4)] {
        let settings = settings_with(skip, ibs, IFlags::default());
        let label = ::std::format!("skip={skip} ibs={ibs}");
        let mut input = opened(Input::new_file(&path, &settings), &label);
        let file = source_file(&mut input, &label);
        ::std::assert_eq!(file.stream_position().unwrap(), skip, "{label}: offset");
        ::std::assert_eq!(rest(file), &CONTENT[skip as usize..], "{label}: bytes after the skip");
    }
    ''',
    'skip_past_the_end_of_the_file_is_accepted': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("input");
    ::std::fs::write(&path, CONTENT).unwrap();
    for skip in [11, 512, 4096, 1 << 20] {
        let settings = settings_with(skip, 512, IFlags::default());
        let label = ::std::format!("skip={skip}");
        let mut input = opened(Input::new_file(&path, &settings), &label);
        let file = source_file(&mut input, &label);
        ::std::assert_eq!(file.stream_position().unwrap(), skip, "{label}: offset");
        ::std::assert_eq!(rest(file), b"", "{label}: bytes after the skip");
        ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 10, "{label}: file length");
    }
    ''',
    'dev_null_accepts_skips_up_to_i64_max': r'''
    for skip in [1, 4096, i64::MAX as u64] {
        let settings = settings_with(skip, 512, IFlags::default());
        let label = ::std::format!("/dev/null skip={skip}");
        let mut input = opened(Input::new_file(Path::new("/dev/null"), &settings), &label);
        let file = source_file(&mut input, &label);
        ::std::assert_eq!(status_flags(file), ::libc::O_RDONLY, "{label}: F_GETFL without O_LARGEFILE");
        ::std::assert_eq!(file.stream_position().unwrap(), 0, "{label}: offset");
        ::std::assert_eq!(rest(file), b"", "{label}: bytes");
    }
    ''',
    'open_failures_report_the_failed_to_open_context': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = dir.path().join("plain");
    ::std::fs::write(&plain, CONTENT).unwrap();
    ::std::os::unix::fs::symlink("loop", dir.path().join("loop")).unwrap();
    ::std::os::unix::fs::symlink("missing-target", dir.path().join("dangling")).unwrap();
    let settings = settings_with(3, 4, IFlags::default());
    let cases: [(&str, PathBuf, &str); 8] = [
        ("missing file", dir.path().join("missing"), "No such file or directory"),
        ("empty name", PathBuf::new(), "No such file or directory"),
        ("name below a regular file", plain.join("x"), "Not a directory"),
        ("dangling link", dir.path().join("dangling"), "No such file or directory"),
        ("self-referencing link", dir.path().join("loop"), "Too many levels of symbolic links"),
        ("256-byte component", dir.path().join("n".repeat(256)), "File name too long"),
        ("path of 4096 bytes or more", padded_path(dir.path(), 4096), "File name too long"),
        ("interior NUL", dir.path().join(OsStr::from_bytes(b"in\0put")), "file name contained an unexpected NUL byte"),
    ];
    for (label, path, strerror) in &cases {
        assert_refused(path, &settings, strerror, label);
    }
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("missing-target")).is_err(), "dangling target");
    ::std::assert_eq!(::std::fs::read(&plain).unwrap(), CONTENT, "plain file bytes");
    ''',
    'input_flags_are_added_to_the_open_flags': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("input");
    ::std::fs::write(&path, CONTENT).unwrap();
    let flags: [(&str, IFlags, i32); 8] = [
        ("dsync", IFlags { dsync: true, ..IFlags::default() }, ::libc::O_DSYNC),
        ("sync", IFlags { sync: true, ..IFlags::default() }, ::libc::O_SYNC),
        ("nonblock", IFlags { nonblock: true, ..IFlags::default() }, ::libc::O_NONBLOCK),
        ("noatime", IFlags { noatime: true, ..IFlags::default() }, ::libc::O_NOATIME),
        ("nofollow", IFlags { nofollow: true, ..IFlags::default() }, ::libc::O_NOFOLLOW),
        ("noctty", IFlags { noctty: true, ..IFlags::default() }, 0),
        ("dsync, sync, nonblock, noatime, nofollow and noctty",
            IFlags { dsync: true, sync: true, nonblock: true, noatime: true, nofollow: true, noctty: true,
                     ..IFlags::default() },
            ::libc::O_DSYNC | ::libc::O_SYNC | ::libc::O_NONBLOCK | ::libc::O_NOATIME | ::libc::O_NOFOLLOW),
        ("cio, nocache, nolinks, binary, text, fullblock, count_bytes and skip_bytes",
            IFlags { cio: true, nocache: true, nolinks: true, binary: true, text: true, fullblock: true,
                     count_bytes: true, skip_bytes: true, ..IFlags::default() },
            0),
    ];
    for (label, iflags, expected) in flags {
        let settings = settings_with(2, 4, iflags);
        let mut input = opened(Input::new_file(&path, &settings), label);
        let file = source_file(&mut input, label);
        ::std::assert_eq!(status_flags(file), ::libc::O_RDONLY | expected, "{label}: F_GETFL without O_LARGEFILE");
        ::std::assert_eq!(descriptor_flags(file), ::libc::FD_CLOEXEC, "{label}: F_GETFD");
        ::std::assert_eq!(file.stream_position().unwrap(), 2, "{label}: offset");
        ::std::assert_eq!(rest(file), &CONTENT[2..], "{label}: bytes after the skip");
    }
    ''',
    'directory_flag_opens_directories_and_refuses_regular_files': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = dir.path().join("plain");
    let sub = dir.path().join("sub");
    ::std::fs::write(&plain, CONTENT).unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    ::std::os::unix::fs::symlink("sub", dir.path().join("sub-link")).unwrap();
    let directory = settings_with(0, 4, IFlags { directory: true, ..IFlags::default() });
    for (label, path) in [("directory", sub.clone()), ("link to a directory", dir.path().join("sub-link"))] {
        let mut input = opened(Input::new_file(&path, &directory), label);
        let source = source_file(&mut input, label);
        ::std::assert_eq!(status_flags(source), ::libc::O_RDONLY | ::libc::O_DIRECTORY,
            "{label}: F_GETFL without O_LARGEFILE");
        ::std::assert_eq!(identity(&source.metadata().unwrap()), identity(&::std::fs::metadata(&sub).unwrap()),
            "{label}: opened directory identity");
        let mut byte = [0u8; 1];
        ::std::assert_eq!(source.read(&mut byte).map_err(|error| error.raw_os_error()).err(),
            Some(Some(::libc::EISDIR)), "{label}: read");
    }
    assert_refused(&plain, &directory, "Not a directory", "regular file with iflag=directory");
    let plain_settings = settings_with(0, 4, IFlags::default());
    let mut input = opened(Input::new_file(&sub, &plain_settings), "directory without iflag=directory");
    let source = source_file(&mut input, "directory without iflag=directory");
    ::std::assert_eq!(status_flags(source), ::libc::O_RDONLY, "directory without iflag=directory: F_GETFL");
    ''',
    'nofollow_refuses_a_final_symlink_that_is_followed_otherwise': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let link = dir.path().join("link");
    ::std::fs::write(&target, CONTENT).unwrap();
    ::std::os::unix::fs::symlink("target", &link).unwrap();
    ::std::os::unix::fs::symlink(".", dir.path().join("here")).unwrap();
    let plain = settings_with(4, 4, IFlags::default());
    let mut input = opened(Input::new_file(&link, &plain), "link without nofollow");
    let file = source_file(&mut input, "link without nofollow");
    ::std::assert_eq!(identity(&file.metadata().unwrap()), identity(&::std::fs::metadata(&target).unwrap()),
        "link without nofollow: opened file identity");
    ::std::assert_eq!(rest(file), b"456789", "link without nofollow: bytes after the skip");
    let nofollow = settings_with(4, 4, IFlags { nofollow: true, ..IFlags::default() });
    assert_refused(&link, &nofollow, "Too many levels of symbolic links", "link with nofollow");
    let mut input = opened(Input::new_file(&dir.path().join("here").join("target"), &nofollow),
        "link in a directory component with nofollow");
    let file = source_file(&mut input, "link in a directory component with nofollow");
    ::std::assert_eq!(rest(file), b"456789", "link in a directory component with nofollow: bytes after the skip");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    ''',
    'direct_flag_reaches_the_open_of_dev_null': r'''
    for (label, iflags) in [
        ("/dev/null with iflag=direct", IFlags { direct: true, ..IFlags::default() }),
        ("/dev/null with iflag=direct,dsync,nonblock", IFlags { direct: true, dsync: true, nonblock: true, ..IFlags::default() }),
    ] {
        let settings = settings_with(0, 512, iflags);
        assert_refused(Path::new("/dev/null"), &settings, "Invalid input", label);
    }
    let plain = settings_with(0, 512, IFlags::default());
    let mut input = opened(Input::new_file(Path::new("/dev/null"), &plain), "/dev/null without iflag=direct");
    let file = source_file(&mut input, "/dev/null without iflag=direct");
    ::std::assert_eq!(rest(file), b"", "/dev/null without iflag=direct: bytes");
    ''',
    'skip_on_a_pipe_reports_illegal_seek_without_context': r'''
    let (reader, writer) = ::std::io::pipe().unwrap();
    ::std::mem::drop(writer);
    let path = PathBuf::from(::std::format!("/proc/self/fd/{}", reader.as_raw_fd()));
    let skipping = settings_with(3, 4, IFlags::default());
    let descriptors = open_fd_count();
    let error = refused(Input::new_file(&path, &skipping), "pipe with skip=3");
    ::std::assert_eq!(error.to_string(), "Illegal seek", "pipe with skip=3: error text");
    ::std::assert_eq!(error.code(), 1, "pipe with skip=3: exit code");
    ::std::assert_eq!(open_fd_count(), descriptors, "pipe with skip=3: open descriptors after the call");
    let plain = settings_with(0, 4, IFlags::default());
    let mut input = opened(Input::new_file(&path, &plain), "pipe without skip");
    let file = source_file(&mut input, "pipe without skip");
    ::std::assert_eq!(status_flags(file), ::libc::O_RDONLY, "pipe without skip: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(rest(file), b"", "pipe without skip: bytes");
    ''',
    'relative_dash_and_non_utf8_names_open_the_named_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let name = OsStr::from_bytes(b"in-\xff");
    ::std::fs::write(dir.path().join(name), b"non-UTF-8 name").unwrap();
    ::std::fs::write(dir.path().join("-"), b"dash name").unwrap();
    let absolute = dir.path().join(name);
    let settings = settings_with(4, 4, IFlags::default());
    let _cwd = CwdGuard::enter(dir.path());
    for (label, path, expected) in [
        ("relative non-UTF-8 name", PathBuf::from(name), &b"UTF-8 name"[..]),
        ("relative name -", PathBuf::from("-"), &b" name"[..]),
        ("absolute non-UTF-8 name", absolute, &b"UTF-8 name"[..]),
    ] {
        let mut input = opened(Input::new_file(&path, &settings), label);
        let file = source_file(&mut input, label);
        ::std::assert_eq!(rest(file), expected, "{label}: bytes after the skip");
    }
    ''',
    'localized_open_error_names_the_quoted_path': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let missing = dir.path().join("missing input");
    let settings = settings_with(0, 512, IFlags::default());
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let descriptors = open_fd_count();
    let error = refused(Input::new_file(&missing, &settings), "localized missing file");
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    let expected = ::std::format!("failed to open {}: No such file or directory", missing.quote());
    ::std::assert_eq!(error.to_string(), expected, "localized missing file: error text");
    ::std::assert_eq!(error.code(), 1, "localized missing file: exit code");
    ::std::assert_eq!(open_fd_count(), descriptors, "localized missing file: open descriptors after the call");
    ''',
}
