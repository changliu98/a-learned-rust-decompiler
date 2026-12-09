"""Supplemental cases for uu_split::platform::unix::instantiate_current_writer."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 4493
# Uses and helpers every case shares, emitted once at the top of the test module.
# Filter commands write only to files in the case's directory; each filter's
# standard input is closed and its shell reaped before anything is asserted.
PRELUDE = r'''use super::*;
use crate::platform::Writer;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::{MetadataExt, PermissionsExt};
use ::std::panic::{AssertUnwindSafe, catch_unwind};
use ::std::path::{Path, PathBuf};
use ::std::process::ExitStatus;
use ::uucore::display::Quotable;
use ::uucore::libc;

const OVERWRITE: &str = "split-error-would-overwrite-input";
const REOPEN: &str = "split-error-unable-to-reopen-file";
const KERNEL_O_LARGEFILE: i32 = 0o100000;
const COPY: &str = "cat > \"$FILE\"";
const RECORD_FILE: &str = "printf '%s|%s' \"${FILE+set}\" \"$FILE\" > seen-file";
const RECORD_ARGS: &str = "printf '%s\\n' \"$0\" \"$#\" > seen-args\nprintf 'second line;%s\\n' 'quoted words' >> seen-args";

fn call(filter: Option<&str>, input: impl AsRef<OsStr>, filename: impl AsRef<OsStr>, is_new: bool) -> ::std::io::Result<Writer> {
    instantiate_current_writer(filter, input.as_ref(), filename.as_ref(), is_new)
}

/// Closes the shell's standard input and waits for the shell.
fn reap(filter: &mut FilterWriter) -> ExitStatus {
    ::std::mem::drop(filter.shell_process.stdin.take());
    filter.shell_process.wait().unwrap()
}

fn describe(result: ::std::io::Result<Writer>) -> String {
    match result {
        Ok(Writer::File(_)) => String::from("Writer::File"),
        Ok(Writer::Filter(mut filter)) => ::std::format!("Writer::Filter, shell {}", reap(&mut filter)),
        Err(error) => ::std::format!("error {:?}", error.to_string()),
    }
}

fn file_writer(result: ::std::io::Result<Writer>, label: &str) -> File {
    match result {
        Ok(Writer::File(file)) => file,
        other => ::std::panic!("{label}: returned {}", describe(other)),
    }
}

fn filter_writer(result: ::std::io::Result<Writer>, label: &str) -> FilterWriter {
    match result {
        Ok(Writer::Filter(filter)) => filter,
        other => ::std::panic!("{label}: returned {}", describe(other)),
    }
}

fn failed(result: ::std::io::Result<Writer>, label: &str) -> ::std::io::Error {
    match result {
        Err(error) => error,
        other => ::std::panic!("{label}: returned {}", describe(other)),
    }
}

/// Runs a filter to completion: its shell must exit with status 0.
fn finished(result: ::std::io::Result<Writer>, label: &str) {
    let mut filter = filter_writer(result, label);
    let status = reap(&mut filter);
    ::std::mem::drop(filter);
    ::std::assert!(status.success(), "{label}: shell {status}");
}

fn assert_message(error: &::std::io::Error, text: &str, label: &str) {
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

fn quoted_error(name: &Path, strerror: &str) -> String {
    ::std::format!("{}: {}", name.as_os_str().quote(), strerror)
}

fn fcntl_value(fd: i32, command: i32) -> i32 {
    let value = unsafe { libc::fcntl(fd, command) };
    ::std::assert!(value >= 0, "fcntl({fd}, {command}) failed");
    value
}

fn assert_handle(file: &File, status: i32, label: &str) {
    ::std::assert_eq!(fcntl_value(file.as_raw_fd(), libc::F_GETFL) & !KERNEL_O_LARGEFILE, status,
        "{label}: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(fcntl_value(file.as_raw_fd(), libc::F_GETFD), libc::FD_CLOEXEC, "{label}: F_GETFD");
}

fn assert_unreadable(file: &mut File, label: &str) {
    let mut byte = [0u8; 1];
    ::std::assert_eq!(file.read(&mut byte).map_err(|error| error.raw_os_error()).err(),
        Some(Some(libc::EBADF)), "{label}: read on the handle");
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn set_mode(path: &Path, mode: u32) {
    ::std::fs::set_permissions(path, ::std::fs::Permissions::from_mode(mode)).unwrap();
}

fn joined(base: &Path, suffix: &[u8]) -> OsString {
    let mut name = base.as_os_str().to_os_string();
    name.push(OsStr::from_bytes(suffix));
    name
}

fn with_suffix(prefix: &[u8], name: &[u8]) -> Vec<u8> {
    let mut bytes = prefix.to_vec();
    bytes.extend_from_slice(name);
    bytes
}

fn environment() -> Vec<(OsString, OsString)> {
    let mut pairs: Vec<(OsString, OsString)> = ::std::env::vars_os().collect();
    pairs.sort();
    pairs
}

fn payload_text(payload: Box<dyn ::std::any::Any + Send>) -> String {
    match payload.downcast::<String>() {
        Ok(text) => *text,
        Err(payload) => match payload.downcast::<&'static str>() {
            Ok(text) => (*text).to_string(),
            Err(_) => String::from("<panic payload that is not text>"),
        },
    }
}

struct UmaskGuard(libc::mode_t);

impl UmaskGuard {
    fn set(mask: libc::mode_t) -> Self {
        Self(unsafe { libc::umask(mask) })
    }
}

impl Drop for UmaskGuard {
    fn drop(&mut self) {
        unsafe { libc::umask(self.0) };
    }
}

/// Puts `fd` on descriptor 0 (or closes descriptor 0) until dropped.
struct StdinGuard(i32);

impl StdinGuard {
    fn set(fd: Option<i32>) -> Self {
        let saved = unsafe { libc::fcntl(0, libc::F_DUPFD_CLOEXEC, 3) };
        ::std::assert!(saved >= 0, "duplicating descriptor 0");
        let status = match fd {
            Some(fd) => unsafe { libc::dup2(fd, 0) },
            None => unsafe { libc::close(0) },
        };
        ::std::assert!(status >= 0, "replacing descriptor 0");
        Self(saved)
    }
}

impl Drop for StdinGuard {
    fn drop(&mut self) {
        unsafe {
            libc::dup2(self.0, 0);
            libc::close(self.0);
        }
    }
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
    fn set(key: &'static str, value: impl AsRef<OsStr>) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::set_var(key, value) };
        Self { key, previous }
    }

    fn unset(key: &'static str) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::remove_var(key) };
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

struct ProcessSnapshot {
    descriptors: usize,
    umask: String,
    cwd: PathBuf,
    environment: Vec<(OsString, OsString)>,
    exit_code: i32,
}

impl ProcessSnapshot {
    fn take() -> Self {
        let status = ::std::fs::read_to_string("/proc/self/status").unwrap();
        let umask = status.lines().find(|line| line.starts_with("Umask:")).unwrap_or("").to_string();
        Self {
            descriptors: open_fd_count(),
            umask,
            cwd: ::std::env::current_dir().unwrap(),
            environment: environment(),
            exit_code: ::uucore::error::get_exit_code(),
        }
    }

    fn assert_unchanged(&self, label: &str) {
        let now = Self::take();
        ::std::assert_eq!(now.descriptors, self.descriptors, "{label}: open descriptors");
        ::std::assert_eq!(now.umask, self.umask, "{label}: umask");
        ::std::assert_eq!(now.cwd, self.cwd, "{label}: current directory");
        let changed: Vec<&OsString> = self.environment.iter().filter(|pair| !now.environment.contains(pair))
            .chain(now.environment.iter().filter(|pair| !self.environment.contains(pair)))
            .map(|(key, _)| key).collect();
        ::std::assert!(changed.is_empty(), "{label}: changed environment variables {changed:?}");
        ::std::assert_eq!(now.exit_code, self.exit_code, "{label}: uucore exit code");
    }
}
'''
CASES = {
    'new_file_writer_creates_a_write_only_output_at_offset_zero': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("xaa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let mut file = file_writer(call(None, &input, &output, true), "new output");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert!(metadata.is_file(), "new output: regular file");
    ::std::assert_eq!(metadata.len(), 0, "new output: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "new output: mode under umask 022");
    ::std::assert_eq!(metadata.nlink(), 1, "new output: links");
    ::std::assert_eq!(file_identity(&file), identity(&output), "new output: handle identity");
    ::std::assert_eq!(listing(dir.path()), [OsString::from("input"), OsString::from("xaa")], "directory entries");
    assert_handle(&file, libc::O_WRONLY, "new output");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "new output: offset");
    assert_unreadable(&mut file, "new output");
    file.write_all(b"abcdef").unwrap();
    file.seek(SeekFrom::Start(2)).unwrap();
    file.write_all(b"Z").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"abZdef", "bytes after write, seek to 2 and write");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'new_file_writer_truncates_an_existing_output_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("xab");
    let sibling = dir.path().join("xab-hard-link");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&output, b"old output with a long tail").unwrap();
    set_mode(&output, 0o640);
    ::std::fs::hard_link(&output, &sibling).unwrap();
    let before = identity(&output);
    let mut file = file_writer(call(None, &input, &output, true), "existing output");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "existing output: identity");
    ::std::assert_eq!(file_identity(&file), before, "existing output: handle identity");
    ::std::assert_eq!(metadata.len(), 0, "existing output: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "existing output: mode");
    ::std::assert_eq!(metadata.nlink(), 2, "existing output: links");
    assert_handle(&file, libc::O_WRONLY, "existing output");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "existing output: offset");
    file.write_all(b"new").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&sibling).unwrap(), b"new", "bytes seen through the hard-link sibling");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'new_file_writer_reports_the_create_or_truncate_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let hard = dir.path().join("input-hard-link");
    let read_only = dir.path().join("read-only");
    let sub = dir.path().join("sub");
    let missing = dir.path().join("missing-parent").join("xaa");
    ::std::fs::write(&input, b"never truncate this input").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::fs::create_dir(&sub).unwrap();
    let entries = listing(dir.path());
    let descriptors = open_fd_count();
    let error = failed(call(None, &input, &input, true), "output is the input");
    assert_message(&error, OVERWRITE, "output is the input");
    let error = failed(call(None, &input, &hard, true), "output is a hard link of the input");
    assert_message(&error, OVERWRITE, "output is a hard link of the input");
    let error = failed(call(None, &input, &missing, true), "missing parent");
    assert_message(&error, &quoted_error(&missing, "No such file or directory"), "missing parent");
    let error = failed(call(None, &input, &sub, true), "directory output");
    assert_message(&error, &quoted_error(&sub, "Is a directory"), "directory output");
    let error = failed(call(None, &input, &read_only, true), "0444 output");
    assert_message(&error, &quoted_error(&read_only, "Permission denied"), "0444 output");
    let reader = File::open(&input).unwrap();
    {
        let _stdin = StdinGuard::set(Some(reader.as_raw_fd()));
        let error = failed(call(None, "-", &hard, true), "input - on standard input of the output's file");
        assert_message(&error, OVERWRITE, "input - on standard input of the output's file");
    }
    ::std::mem::drop(reader);
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the refusals");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"never truncate this input", "input bytes");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "0444 output bytes");
    ''',
    'reopened_writer_appends_to_the_existing_output_without_truncating': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("xac");
    let sibling = dir.path().join("xac-hard-link");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&output, b"old bytes|").unwrap();
    set_mode(&output, 0o600);
    ::std::fs::hard_link(&output, &sibling).unwrap();
    let before = identity(&output);
    let entries = listing(dir.path());
    let mut file = file_writer(call(None, &input, &output, false), "reopened output");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "reopened output: identity");
    ::std::assert_eq!(file_identity(&file), before, "reopened output: handle identity");
    ::std::assert_eq!(metadata.len(), 10, "reopened output: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o600, "reopened output: mode");
    assert_handle(&file, libc::O_WRONLY | libc::O_APPEND, "reopened output");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "reopened output: offset before writing");
    assert_unreadable(&mut file, "reopened output");
    file.write_all(b"appended").unwrap();
    file.seek(SeekFrom::Start(0)).unwrap();
    file.write_all(b"+again").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&sibling).unwrap(), b"old bytes|appended+again", "bytes after appending twice");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    let link = dir.path().join("link-to-xac");
    ::std::os::unix::fs::symlink("xac", &link).unwrap();
    let mut file = file_writer(call(None, &input, &link, false), "reopened through a symbolic link");
    ::std::assert_eq!(file_identity(&file), before, "reopened through a symbolic link: handle identity");
    file.write_all(b"|linked").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"old bytes|appended+again|linked", "bytes after appending through the link");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    let mut null = file_writer(call(None, &input, "/dev/null", false), "/dev/null reopened");
    assert_handle(&null, libc::O_WRONLY | libc::O_APPEND, "/dev/null reopened");
    null.write_all(b"discarded").unwrap();
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'reopened_writer_failures_report_unable_to_reopen_and_create_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let plain = dir.path().join("plain");
    let read_only = dir.path().join("read-only");
    let read_only_input = dir.path().join("read-only-input");
    let sub = dir.path().join("sub");
    let dangling = dir.path().join("dangling-link");
    let missing_target = dir.path().join("missing-target");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::fs::write(&read_only_input, b"read-only input bytes").unwrap();
    set_mode(&read_only_input, 0o444);
    ::std::fs::create_dir(&sub).unwrap();
    ::std::os::unix::fs::symlink(&missing_target, &dangling).unwrap();
    let entries = listing(dir.path());
    let descriptors = open_fd_count();
    let outputs: [(&str, OsString); 10] = [
        ("missing output", dir.path().join("missing").into_os_string()),
        ("dangling symbolic link", dangling.clone().into_os_string()),
        ("directory", sub.clone().into_os_string()),
        ("0444 file", read_only.clone().into_os_string()),
        ("output below a missing directory", dir.path().join("missing-dir").join("xaa").into_os_string()),
        ("output below a regular file", plain.join("xaa").into_os_string()),
        ("empty name", OsString::new()),
        ("name with a NUL byte", joined(&input, b"\0suffix")),
        ("regular file name with a trailing slash", joined(&plain, b"/")),
        ("256-byte component", dir.path().join("n".repeat(256)).into_os_string()),
    ];
    for (label, output) in &outputs {
        let error = failed(call(None, &input, output, false), label);
        assert_message(&error, REOPEN, label);
    }
    let error = failed(call(None, &read_only_input, &read_only_input, false), "0444 output that is also the input");
    assert_message(&error, REOPEN, "0444 output that is also the input");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the failures");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "directory output entries");
    ::std::assert!(::std::fs::symlink_metadata(&missing_target).is_err(), "dangling target not created");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "0444 file bytes");
    ::std::assert_eq!(::std::fs::read(&plain).unwrap(), b"plain bytes", "plain file bytes");
    ''',
    'reopened_writer_rejects_aliases_of_the_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let hard = dir.path().join("hard-link");
    let relative = dir.path().join("relative-link");
    let input_link = dir.path().join("input-link");
    let sub = dir.path().join("sub");
    ::std::fs::write(&input, b"never truncate this input").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    ::std::os::unix::fs::symlink("input", &relative).unwrap();
    ::std::os::unix::fs::symlink("input", &input_link).unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let reader = File::open(&input).unwrap();
    let proc_alias = PathBuf::from(::std::format!("/proc/self/fd/{}", reader.as_raw_fd()));
    let dotdot = sub.join("..").join("input");
    let before = identity(&input);
    let entries = listing(dir.path());
    let descriptors = open_fd_count();
    for (label, input_name, alias) in [
        ("output is the input path", &input, &input),
        ("hard link", &input, &hard),
        ("relative symbolic link", &input, &relative),
        ("sub/../input spelling", &input, &dotdot),
        ("/proc/self/fd alias of a read-only handle", &input, &proc_alias),
        ("input is a symbolic link to the output", &input_link, &input),
        ("input is a symbolic link to a hard link of the output", &input_link, &hard),
    ] {
        let error = failed(call(None, input_name, alias, false), label);
        assert_message(&error, OVERWRITE, label);
        ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"never truncate this input", "{label}: input bytes");
        ::std::assert_eq!(identity(&input), before, "{label}: input identity");
        ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the call");
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ''',
    'reopened_writer_with_dash_input_compares_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let target = dir.path().join("target");
    let hard = dir.path().join("target-hard-link");
    let other = dir.path().join("other");
    ::std::fs::write(&target, b"standard input bytes").unwrap();
    ::std::fs::write(&other, b"other bytes").unwrap();
    ::std::fs::hard_link(&target, &hard).unwrap();
    let target_reader = File::open(&target).unwrap();
    let other_reader = File::open(&other).unwrap();
    {
        let _stdin = StdinGuard::set(Some(target_reader.as_raw_fd()));
        let error = failed(call(None, "-", &target, false), "standard input on the output");
        assert_message(&error, OVERWRITE, "standard input on the output");
        let error = failed(call(None, "-", &hard, false), "standard input on a hard link of the output");
        assert_message(&error, OVERWRITE, "standard input on a hard link of the output");
    }
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"standard input bytes", "bytes after the refusals");
    {
        let _stdin = StdinGuard::set(Some(other_reader.as_raw_fd()));
        let mut file = file_writer(call(None, "-", &target, false), "standard input on another file");
        assert_handle(&file, libc::O_WRONLY | libc::O_APPEND, "standard input on another file");
        file.write_all(b"+more").unwrap();
    }
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"standard input bytes+more", "bytes after appending");
    {
        let _stdin = StdinGuard::set(None);
        let descriptors = open_fd_count();
        let result = call(None, "-", &target, false);
        let descriptor_0 = ::std::fs::metadata("/proc/self/fd/0").is_ok();
        let error = failed(result, "descriptor 0 closed");
        assert_message(&error, OVERWRITE, "descriptor 0 closed: the reopened output is descriptor 0");
        ::std::assert!(!descriptor_0, "descriptor 0 is open after the call");
        ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the call");
    }
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"standard input bytes+more", "bytes after the last refusal");
    ''',
    'localized_errors_name_the_quoted_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let alias = dir.path().join("out link");
    let missing = dir.path().join("missing part");
    ::std::fs::write(&input, b"localized input").unwrap();
    ::std::fs::hard_link(&input, &alias).unwrap();
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let reopen = call(None, &input, &missing, false);
    let overwrite = call(None, &input, &alias, false);
    let created = call(None, &input, &alias, true);
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let reopen = failed(reopen, "missing output reopened");
    let overwrite = failed(overwrite, "input alias reopened");
    let created = failed(created, "input alias as a new output");
    let quoted_missing = missing.as_os_str().quote().to_string();
    let quoted_alias = alias.as_os_str().quote().to_string();
    assert_message(&reopen, &::std::format!("unable to re-open {quoted_missing}; aborting"), "missing output reopened");
    assert_message(&overwrite, &::std::format!("{quoted_alias} would overwrite input; aborting"), "input alias reopened");
    assert_message(&created, &::std::format!("{quoted_alias} would overwrite input; aborting"), "input alias as a new output");
    ::std::assert!(::std::fs::symlink_metadata(&missing).is_err(), "missing output not created");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"localized input", "input bytes");
    ''',
    'filter_writes_reach_the_command_through_a_pipe': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::unset("FILE");
    let output = dir.path().join("filtered");
    let result = call(Some(COPY), "input", &output, true);
    let mut filter = filter_writer(result, "cat filter");
    let piped = filter.shell_process.stdin.is_some();
    let captured = (filter.shell_process.stdout.is_some(), filter.shell_process.stderr.is_some());
    let first = filter.write_all(b"first chunk\n").map_err(|error| error.to_string());
    let second = filter.write_all(b"second chunk \xff without newline").map_err(|error| error.to_string());
    let flushed = filter.flush().map_err(|error| error.to_string());
    let status = reap(&mut filter);
    ::std::mem::drop(filter);
    ::std::assert!(piped, "shell standard input is piped");
    ::std::assert_eq!(captured, (false, false), "shell standard output and error captured");
    ::std::assert_eq!((first, second, flushed), (Ok(()), Ok(()), Ok(())), "writes and flush");
    ::std::assert!(status.success(), "shell {status}");
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"first chunk\nsecond chunk \xff without newline", "bytes the command wrote");
    ''',
    'filter_sets_file_to_the_exact_filename_and_restores_its_value': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let absolute = dir.path().join("absolute-xab");
    for name in [
        &b"xaa"[..], &b""[..], &b"missing-dir/x ab"[..], &b"\xff\xfe-bytes"[..], &b"line\nbreak"[..],
        &b"-"[..], &b"$HOME 'q' \"d\" `x`"[..], absolute.as_os_str().as_bytes(),
    ] {
        let label = ::std::format!("filename {:?}", OsStr::from_bytes(name));
        let _ = ::std::fs::remove_file("seen-file");
        let result = call(Some(RECORD_FILE), "input", OsStr::from_bytes(name), true);
        let file_after = ::std::env::var_os("FILE");
        finished(result, &label);
        ::std::assert_eq!(file_after, Some(OsString::from("previous FILE value")), "{label}: FILE in this process after the call");
        ::std::assert_eq!(::std::fs::read("seen-file").unwrap(), with_suffix(b"set|", name), "{label}: FILE in the shell");
    }
    ::std::assert_eq!(listing(dir.path()), [OsString::from("seen-file")], "directory entries");
    ''',
    'filter_leaves_an_absent_file_variable_absent': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::unset("FILE");
    for name in [&b"xab"[..], &b""[..]] {
        let label = ::std::format!("filename {:?}", OsStr::from_bytes(name));
        let _ = ::std::fs::remove_file("seen-file");
        let before = environment();
        let result = call(Some(RECORD_FILE), "input", OsStr::from_bytes(name), false);
        let after = environment();
        finished(result, &label);
        ::std::assert!(after == before, "{label}: environment after the call");
        ::std::assert_eq!(::std::env::var_os("FILE"), None, "{label}: FILE after the call");
        ::std::assert_eq!(::std::fs::read("seen-file").unwrap(), with_suffix(b"set|", name), "{label}: FILE in the shell");
    }
    ''',
    'filter_runs_the_shell_named_by_shell_with_dash_c_and_the_command': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _file = EnvGuard::unset("FILE");
    let link = dir.path().join("linked-shell");
    ::std::os::unix::fs::symlink("/bin/sh", &link).unwrap();
    for shell in [link.into_os_string(), OsString::from("/bin/./sh"), OsString::from("/bin/sh")] {
        let label = ::std::format!("SHELL {shell:?}");
        let _ = ::std::fs::remove_file("seen-args");
        let _shell = EnvGuard::set("SHELL", &shell);
        finished(call(Some(RECORD_ARGS), "input", "xaa", true), &label);
        let mut expected = shell.as_bytes().to_vec();
        expected.extend_from_slice(b"\n0\nsecond line;quoted words\n");
        ::std::assert_eq!(::std::fs::read("seen-args").unwrap(), expected, "{label}: $0, $# and the second command");
    }
    ''',
    'filter_uses_bin_sh_when_shell_is_unset_or_not_unicode': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _file = EnvGuard::unset("FILE");
    {
        let _shell = EnvGuard::unset("SHELL");
        finished(call(Some(RECORD_ARGS), "input", "xaa", true), "SHELL unset");
        ::std::assert_eq!(::std::fs::read("seen-args").unwrap(), b"/bin/sh\n0\nsecond line;quoted words\n", "SHELL unset: $0, $# and the second command");
        ::std::assert_eq!(::std::env::var_os("SHELL"), None, "SHELL after the call");
    }
    ::std::fs::remove_file("seen-args").unwrap();
    {
        let _shell = EnvGuard::set("SHELL", OsStr::from_bytes(b"/nonexistent-\xff/sh"));
        finished(call(Some(RECORD_ARGS), "input", "xaa", true), "SHELL not UTF-8");
        ::std::assert_eq!(::std::fs::read("seen-args").unwrap(), b"/bin/sh\n0\nsecond line;quoted words\n", "SHELL not UTF-8: $0, $# and the second command");
    }
    ''',
    'filter_spawn_failures_are_returned_and_file_is_restored': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let plain = dir.path().join("plain-shell");
    ::std::fs::write(&plain, b"#!/bin/sh\nexit 0\n").unwrap();
    set_mode(&plain, 0o644);
    let missing = dir.path().join("missing-shell");
    for (label, shell, kind, text) in [
        ("SHELL names a missing file", missing.as_path(), ErrorKind::NotFound, "No such file or directory (os error 2)"),
        ("SHELL names a directory", dir.path(), ErrorKind::PermissionDenied, "Permission denied (os error 13)"),
        ("SHELL names a file without execute permission", plain.as_path(), ErrorKind::PermissionDenied, "Permission denied (os error 13)"),
    ] {
        let _shell = EnvGuard::set("SHELL", shell);
        let before = listing(dir.path());
        let error = failed(call(Some("exit 0"), "input", "xaa", true), label);
        ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
        ::std::assert_eq!(error.to_string(), text, "{label}: error text");
        ::std::assert_eq!(::std::env::var_os("FILE"), Some(OsString::from("previous FILE value")), "{label}: FILE after the call");
        ::std::assert_eq!(listing(dir.path()), before, "{label}: directory entries");
    }
    ''',
    'filter_ignores_input_and_is_new_and_touches_no_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::unset("FILE");
    ::std::fs::write("existing", b"keep these bytes").unwrap();
    let before = identity("existing");
    for (label, input, filename, is_new) in [
        ("input and filename the same existing file, new", "existing", "existing", true),
        ("input and filename the same existing file, reopened", "existing", "existing", false),
        ("missing filename, reopened", "existing", "missing-name", false),
        ("filename in a missing directory, new", "missing-input", "missing-dir/xaa", true),
        ("input -, reopened", "-", "existing", false),
    ] {
        let entries = listing(dir.path());
        finished(call(Some("exit 0"), input, filename, is_new), label);
        ::std::assert_eq!(listing(dir.path()), entries, "{label}: directory entries");
        ::std::assert_eq!(::std::fs::read("existing").unwrap(), b"keep these bytes", "{label}: existing bytes");
        ::std::assert_eq!(identity("existing"), before, "{label}: existing identity");
    }
    ''',
    'filter_with_a_nul_in_the_filename_panics_setting_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let before = environment();
    let outcome = catch_unwind(AssertUnwindSafe(|| call(Some("exit 0"), "input", OsStr::from_bytes(b"xa\0a"), true)));
    let text = match outcome {
        Ok(result) => ::std::format!("<returned {}>", describe(result)),
        Err(payload) => payload_text(payload),
    };
    ::std::assert_eq!(text,
        "failed to set environment variable `\"FILE\"` to `\"xa\\0a\"`: file name contained an unexpected NUL byte",
        "panic message");
    ::std::assert!(environment() == before, "environment after the panic");
    ::std::assert_eq!(listing(dir.path()), Vec::<OsString>::new(), "directory entries");
    ''',
    'writers_leave_descriptors_umask_cwd_environment_and_exit_code_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o027);
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let input = dir.path().join("input");
    let existing = dir.path().join("existing");
    let missing = dir.path().join("missing");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    let before = ProcessSnapshot::take();
    let file = file_writer(call(None, &input, dir.path().join("new-output"), true), "new output");
    ::std::mem::drop(file);
    before.assert_unchanged("new output");
    let file = file_writer(call(None, &input, &existing, false), "reopened output");
    ::std::mem::drop(file);
    before.assert_unchanged("reopened output");
    let error = failed(call(None, &input, &missing, false), "missing output reopened");
    assert_message(&error, REOPEN, "missing output reopened");
    before.assert_unchanged("missing output reopened");
    let error = failed(call(None, &input, &input, false), "input reopened as output");
    assert_message(&error, OVERWRITE, "input reopened as output");
    before.assert_unchanged("input reopened as output");
    finished(call(Some("exit 0"), &input, dir.path().join("filtered"), true), "filter");
    before.assert_unchanged("filter");
    ::std::assert_eq!(::std::fs::read(&existing).unwrap(), b"existing bytes", "existing bytes");
    ::std::assert!(::std::fs::symlink_metadata(&missing).is_err(), "missing output not created");
    ''',
}
