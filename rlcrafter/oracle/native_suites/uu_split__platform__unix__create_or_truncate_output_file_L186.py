"""Supplemental cases for uu_split::platform::unix::create_or_truncate_output_file."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 5964
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{CString, OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::libc;

const OVERWRITE: &str = "split-error-would-overwrite-input";
const KERNEL_O_LARGEFILE: i32 = 0o100000;

fn call(input: impl AsRef<OsStr>, output: impl AsRef<OsStr>) -> ::std::io::Result<File> {
    create_or_truncate_output_file(input.as_ref(), output.as_ref())
}

fn opened(result: ::std::io::Result<File>, label: &str) -> File {
    match result {
        Ok(file) => file,
        Err(error) => ::std::panic!("{label}: {}", shown(&error.to_string())),
    }
}

fn failed(result: ::std::io::Result<File>, label: &str) -> ::std::io::Error {
    let error = match result {
        Ok(_) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    error
}

fn quoted_error(name: &OsStr, strerror: &str) -> String {
    ::std::format!("{}: {}", name.quote(), strerror)
}

/// The text itself, or its length and last 80 bytes when it is longer than 512 bytes.
fn shown(text: &str) -> String {
    if text.len() <= 512 {
        return text.to_string();
    }
    let mut start = text.len() - 80;
    while !text.is_char_boundary(start) {
        start += 1;
    }
    ::std::format!("<{} bytes ending {:?}>", text.len(), &text[start..])
}

fn assert_text(actual: &str, expected: &str, label: &str) {
    if actual.len() <= 512 && expected.len() <= 512 {
        ::std::assert_eq!(actual, expected, "{label}: error text");
    } else {
        ::std::assert!(actual == expected, "{label}: error text {}; expected {}", shown(actual), shown(expected));
    }
}

fn rejected(input: &OsStr, output: &OsStr, label: &str) -> ::std::io::Error {
    let descriptors = open_fd_count();
    let result = create_or_truncate_output_file(input, output);
    let error = failed(result, label);
    ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the call");
    error
}

fn expect_open_error(input: impl AsRef<OsStr>, output: impl AsRef<OsStr>, strerror: &str, label: &str) {
    let error = rejected(input.as_ref(), output.as_ref(), label);
    assert_text(&error.to_string(), &quoted_error(output.as_ref(), strerror), label);
}

fn expect_overwrite_error(input: impl AsRef<OsStr>, output: impl AsRef<OsStr>, label: &str) {
    let error = rejected(input.as_ref(), output.as_ref(), label);
    assert_text(&error.to_string(), OVERWRITE, label);
}

fn fcntl_value(fd: i32, command: i32) -> i32 {
    let value = unsafe { libc::fcntl(fd, command) };
    ::std::assert!(value >= 0, "fcntl({fd}, {command}) failed");
    value
}

fn status_flags(file: &File) -> i32 {
    fcntl_value(file.as_raw_fd(), libc::F_GETFL)
}

fn descriptor_flags(file: &File) -> i32 {
    fcntl_value(file.as_raw_fd(), libc::F_GETFD)
}

fn assert_write_only(file: &File, label: &str) {
    ::std::assert_eq!(status_flags(file) & !KERNEL_O_LARGEFILE, libc::O_WRONLY,
        "{label}: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(descriptor_flags(file), libc::FD_CLOEXEC, "{label}: F_GETFD");
}

fn assert_fresh_write_handle(file: &mut File, label: &str) {
    assert_write_only(file, label);
    ::std::assert_eq!(file.stream_position().ok(), Some(0), "{label}: offset");
    let mut byte = [0u8; 1];
    ::std::assert_eq!(file.read(&mut byte).map_err(|error| error.raw_os_error()).err(),
        Some(Some(libc::EBADF)), "{label}: read on the handle");
}

fn overwrite_check(mut file: File, path: &Path, label: &str) {
    file.write_all(b"abcdef").unwrap();
    file.seek(SeekFrom::Start(2)).unwrap();
    file.write_all(b"Z").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(path).unwrap(), b"abZdef",
        "{label}: bytes after write, seek to 2 and write");
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

fn descriptor_identity(fd: i32) -> Option<(u64, u64)> {
    let metadata = ::std::fs::metadata(::std::format!("/proc/self/fd/{fd}")).ok()?;
    Some((metadata.dev(), metadata.ino()))
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn with_entry(mut names: Vec<OsString>, name: &OsStr) -> Vec<OsString> {
    names.push(name.to_os_string());
    names.sort();
    names
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn set_mode(path: &Path, mode: u32) {
    ::std::fs::set_permissions(path, ::std::fs::Permissions::from_mode(mode)).unwrap();
}

fn make_fifo(path: &Path) {
    let name = CString::new(path.as_os_str().as_bytes()).unwrap();
    ::std::assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0, "mkfifo");
}

fn sealed_memfd(bytes: &[u8]) -> File {
    let fd = unsafe { libc::memfd_create(c"rlcrafter-sealed".as_ptr(), libc::MFD_ALLOW_SEALING | libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    ::std::assert_eq!(unsafe { libc::fcntl(fd, libc::F_ADD_SEALS, libc::F_SEAL_SHRINK) }, 0, "F_ADD_SEALS");
    file
}

fn proc_fd_path(file: &File) -> String {
    ::std::format!("/proc/self/fd/{}", file.as_raw_fd())
}

/// A relative path of exactly `length` bytes: 100-byte directories and a final name.
fn nested_path(length: usize) -> PathBuf {
    let directories = (length - 1) / 101;
    let mut text = ::std::format!("{length:04}{}", "d".repeat(96));
    for _ in 1..directories {
        text.push('/');
        text.push_str(&"d".repeat(100));
    }
    text.push('/');
    text.push_str(&"f".repeat(length - 101 * directories));
    ::std::assert_eq!(text.len(), length, "constructed path length");
    PathBuf::from(text)
}

fn padded_path(base: &Path, minimum: usize) -> OsString {
    let mut path = base.as_os_str().to_os_string();
    while path.len() < minimum {
        path.push("/d");
    }
    path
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

struct ModeGuard {
    path: PathBuf,
    mode: u32,
}

impl ModeGuard {
    fn set(path: &Path, mode: u32) -> Self {
        let previous = ::std::fs::symlink_metadata(path).unwrap().permissions().mode() & 0o7777;
        set_mode(path, mode);
        Self { path: path.to_path_buf(), mode: previous }
    }
}

impl Drop for ModeGuard {
    fn drop(&mut self) {
        let _ = ::std::fs::set_permissions(&self.path, ::std::fs::Permissions::from_mode(self.mode));
    }
}

/// Puts `fd` on descriptor 0 (or closes descriptor 0) until dropped.
struct StdinGuard(i32);

impl StdinGuard {
    fn set(fd: Option<i32>) -> Self {
        let saved = unsafe { libc::dup(0) };
        ::std::assert!(saved >= 0, "dup(0)");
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
        let mut environment: Vec<(OsString, OsString)> = ::std::env::vars_os().collect();
        environment.sort();
        Self {
            descriptors: open_fd_count(),
            umask,
            cwd: ::std::env::current_dir().unwrap(),
            environment,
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
    'new_output_mode_is_0666_masked_by_the_umask': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input").unwrap();
    for mask in [0o000, 0o002, 0o022, 0o027, 0o077] {
        let output = dir.path().join(::std::format!("output-{mask:03o}"));
        let result = {
            let _umask = UmaskGuard::set(mask);
            call(&input, &output)
        };
        let label = ::std::format!("umask {mask:03o}");
        let file = opened(result, &label);
        let metadata = ::std::fs::symlink_metadata(&output).unwrap();
        ::std::assert!(metadata.is_file(), "{label}: regular file");
        ::std::assert_eq!(metadata.len(), 0, "{label}: length");
        ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o666 & !mask, "{label}: mode");
        ::std::assert_eq!(file_identity(&file), identity(&output), "{label}: handle identity");
    }
    ''',
    'new_output_handle_is_write_only_cloexec_not_append_at_offset_zero': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("output");
    ::std::fs::write(&input, b"input").unwrap();
    let mut file = opened(call(&input, &output), "new output");
    assert_fresh_write_handle(&mut file, "new output");
    ::std::assert_eq!(file_identity(&file), identity(&output), "new output: handle identity");
    overwrite_check(file, &output, "new output");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input", "input bytes");
    ''',
    'new_output_creates_exactly_one_entry_and_ignores_the_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let other = dir.path().join("other");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&other, b"other bytes").unwrap();
    let input_identity = identity(&input);
    let stdin_source = File::open(&other).unwrap();
    let scenarios: [(&str, OsString); 3] = [
        ("existing input", input.clone().into_os_string()),
        ("missing input", dir.path().join("missing-input").into_os_string()),
        ("input - with standard input on another file", OsString::from("-")),
    ];
    for (index, (label, input_name)) in scenarios.iter().enumerate() {
        let output = dir.path().join(::std::format!("new-output-{index}"));
        let before = listing(dir.path());
        let result = {
            let _stdin = StdinGuard::set(Some(stdin_source.as_raw_fd()));
            call(input_name, &output)
        };
        let mut file = opened(result, label);
        ::std::assert_eq!(listing(dir.path()), with_entry(before, output.file_name().unwrap()),
            "{label}: directory entries");
        ::std::assert_eq!(file.metadata().unwrap().len(), 0, "{label}: length");
        file.write_all(b"created").unwrap();
        ::std::mem::drop(file);
        ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"created", "{label}: output bytes");
        ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "{label}: input bytes");
        ::std::assert_eq!(identity(&input), input_identity, "{label}: input identity");
        ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"other bytes", "{label}: other bytes");
    }
    ''',
    'new_output_is_created_when_input_names_the_same_missing_path': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let output = dir.path().join("output");
    let file = opened(call(&output, &output), "input == output, both missing");
    ::std::assert_eq!(file_identity(&file), identity(&output), "input == output: handle identity");
    ::std::assert_eq!(file.metadata().unwrap().len(), 0, "input == output: length");
    overwrite_check(file, &output, "input == output, both missing");
    let linked_output = dir.path().join("linked-output");
    let link = dir.path().join("input-link");
    ::std::os::unix::fs::symlink(&linked_output, &link).unwrap();
    let file = opened(call(&link, &linked_output), "input links to the missing output");
    ::std::assert_eq!(file.metadata().unwrap().len(), 0, "input links to the missing output: length");
    overwrite_check(file, &linked_output, "input links to the missing output");
    ::std::assert_eq!(::std::fs::read_link(&link).unwrap(), linked_output, "input link text");
    ''',
    'non_utf8_new_output_is_created_with_exact_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"keep input").unwrap();
    for name in [&b"output-\xff"[..], &b"\xfe\xff"[..]] {
        let name = OsStr::from_bytes(name);
        let output = dir.path().join(name);
        let label = ::std::format!("{name:?}");
        let before = listing(dir.path());
        let mut file = opened(call(&input, &output), &label);
        file.write_all(b"non-UTF-8 name").unwrap();
        ::std::mem::drop(file);
        ::std::assert_eq!(listing(dir.path()), with_entry(before, name), "{label}: directory entries");
        ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"non-UTF-8 name", "{label}: output bytes");
    }
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'existing_output_is_truncated_in_place_keeping_inode_mode_and_links': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("output");
    let sibling = dir.path().join("sibling");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&output, b"old output with a long tail").unwrap();
    set_mode(&output, 0o640);
    ::std::fs::hard_link(&output, &sibling).unwrap();
    let before = identity(&output);
    let entries = listing(dir.path());
    let mut file = opened(call(&input, &output), "existing output");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "output identity");
    ::std::assert_eq!(file_identity(&file), before, "handle identity");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "output mode");
    ::std::assert_eq!(metadata.nlink(), 2, "output links");
    ::std::assert_eq!(metadata.len(), 0, "output length");
    ::std::assert_eq!(::std::fs::metadata(&sibling).unwrap().len(), 0, "hard-link sibling length");
    assert_fresh_write_handle(&mut file, "existing output");
    overwrite_check(file, &sibling, "existing output seen through its hard-link sibling");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'existing_write_only_output_is_reopened_without_read_access': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let output = dir.path().join("write-only-output");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&output, b"write-only output").unwrap();
    set_mode(&output, 0o200);
    let before = identity(&output);
    let mut file = opened(call(&input, &output), "mode 0200 output");
    let metadata = ::std::fs::metadata(&output).unwrap();
    ::std::assert_eq!(metadata.len(), 0, "output length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o200, "output mode");
    ::std::assert_eq!(file_identity(&file), before, "handle identity");
    assert_fresh_write_handle(&mut file, "mode 0200 output");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'existing_output_in_a_read_only_directory_is_truncated_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let locked = dir.path().join("read-only-directory");
    let output = locked.join("output");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::create_dir(&locked).unwrap();
    ::std::fs::write(&output, b"old output").unwrap();
    let before = identity(&output);
    let entries = listing(&locked);
    let _mode = ModeGuard::set(&locked, 0o555);
    let mut file = opened(call(&input, &output), "output in a 0555 directory");
    ::std::assert_eq!(identity(&output), before, "output identity");
    ::std::assert_eq!(file_identity(&file), before, "handle identity");
    ::std::assert_eq!(::std::fs::metadata(&output).unwrap().len(), 0, "output length");
    ::std::assert_eq!(listing(&locked), entries, "directory entries");
    assert_fresh_write_handle(&mut file, "output in a 0555 directory");
    overwrite_check(file, &output, "output in a 0555 directory");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'existing_output_is_truncated_when_the_input_cannot_be_stat': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let output = dir.path().join("output");
    let plain = dir.path().join("plain");
    let locked = dir.path().join("locked");
    ::std::fs::write(&plain, b"plain").unwrap();
    ::std::fs::create_dir(&locked).unwrap();
    ::std::fs::write(locked.join("input"), b"locked input").unwrap();
    ::std::os::unix::fs::symlink("loop", dir.path().join("loop")).unwrap();
    let mut nul_suffix = output.clone().into_os_string();
    nul_suffix.push(OsStr::from_bytes(b"\0suffix"));
    let _cwd = CwdGuard::enter(dir.path());
    let _mode = ModeGuard::set(&locked, 0o000);
    let inputs: [(&str, OsString); 11] = [
        ("missing input", dir.path().join("missing-input").into_os_string()),
        ("input below a 0000 directory", locked.join("input").into_os_string()),
        ("input is the output path followed by a NUL", nul_suffix),
        ("empty input", OsString::new()),
        ("one-byte relative missing input", OsString::from("x")),
        ("input with an interior NUL", OsStr::from_bytes(b"in\0put").to_os_string()),
        ("one NUL byte", OsStr::from_bytes(b"\0").to_os_string()),
        ("input below a regular file", plain.join("x").into_os_string()),
        ("self-referencing input link", dir.path().join("loop").into_os_string()),
        ("input with a 256-byte component", dir.path().join("c".repeat(256)).into_os_string()),
        ("input path of 4096 bytes or more", padded_path(dir.path(), 4096)),
    ];
    for (label, input) in &inputs {
        ::std::fs::write(&output, b"stale output").unwrap();
        let mut file = opened(call(input, &output), label);
        ::std::assert_eq!(::std::fs::metadata(&output).unwrap().len(), 0, "{label}: output length");
        assert_fresh_write_handle(&mut file, label);
    }
    ''',
    'symlinked_outputs_are_followed_and_kept': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let target = dir.path().join("target");
    let absolute = dir.path().join("absolute-link");
    let relative = dir.path().join("relative-link");
    let chained = dir.path().join("chained-link");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::os::unix::fs::symlink(&target, &absolute).unwrap();
    ::std::os::unix::fs::symlink("target", &relative).unwrap();
    ::std::os::unix::fs::symlink("relative-link", &chained).unwrap();
    for (label, link) in [("absolute link", &absolute), ("relative link", &relative), ("chained links", &chained)] {
        ::std::fs::write(&target, b"old target bytes").unwrap();
        let before = identity(&target);
        let text = ::std::fs::read_link(link).unwrap();
        let mut file = opened(call(&input, link), label);
        ::std::assert_eq!(file_identity(&file), before, "{label}: handle identity");
        ::std::assert_eq!(::std::fs::metadata(&target).unwrap().len(), 0, "{label}: target length");
        ::std::assert!(::std::fs::symlink_metadata(link).unwrap().file_type().is_symlink(), "{label}: still a link");
        ::std::assert_eq!(::std::fs::read_link(link).unwrap(), text, "{label}: link text");
        assert_fresh_write_handle(&mut file, label);
        overwrite_check(file, &target, label);
    }
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'same_file_aliases_are_rejected_without_truncation': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let hard = dir.path().join("hard-link");
    let absolute = dir.path().join("absolute-link");
    let relative = dir.path().join("relative-link");
    let sub = dir.path().join("sub");
    ::std::fs::write(&input, b"never truncate this input").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    ::std::os::unix::fs::symlink(&input, &absolute).unwrap();
    ::std::os::unix::fs::symlink("input", &relative).unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let reader = File::open(&input).unwrap();
    let proc_alias = PathBuf::from(proc_fd_path(&reader));
    let dotdot = sub.join("..").join("input");
    let before = identity(&input);
    let entries = listing(dir.path());
    for (label, alias) in [
        ("output is the input path", &input),
        ("hard link", &hard),
        ("absolute symbolic link", &absolute),
        ("relative symbolic link", &relative),
        ("sub/../input spelling", &dotdot),
        ("/proc/self/fd alias of a read-only handle", &proc_alias),
    ] {
        expect_overwrite_error(&input, alias, label);
        ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"never truncate this input", "{label}: input bytes");
        ::std::assert_eq!(identity(&input), before, "{label}: input identity");
        ::std::assert_eq!(listing(dir.path()), entries, "{label}: directory entries");
    }
    ''',
    'symlinked_input_is_resolved_before_the_comparison': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let data = dir.path().join("data");
    let hard = dir.path().join("data-hard-link");
    let link = dir.path().join("input-link");
    let chain = dir.path().join("input-chain");
    ::std::fs::write(&data, b"data bytes").unwrap();
    ::std::fs::hard_link(&data, &hard).unwrap();
    ::std::os::unix::fs::symlink(&data, &link).unwrap();
    ::std::os::unix::fs::symlink("input-link", &chain).unwrap();
    for (label, input, output) in [
        ("input link to the output", &link, &data),
        ("input chain to the output", &chain, &data),
        ("input link to a hard link of the output", &link, &hard),
        ("input chain to a hard link of the output", &chain, &hard),
    ] {
        expect_overwrite_error(input, output, label);
        ::std::assert_eq!(::std::fs::read(&data).unwrap(), b"data bytes", "{label}: data bytes");
    }
    ''',
    'same_file_check_needs_no_read_permission_on_the_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let path = dir.path().join("write-only");
    ::std::fs::write(&path, b"secret").unwrap();
    set_mode(&path, 0o200);
    expect_overwrite_error(&path, &path, "input == output, mode 0200");
    let metadata = ::std::fs::metadata(&path).unwrap();
    ::std::assert_eq!(metadata.len(), 6, "length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o200, "mode");
    ''',
    'non_utf8_same_file_aliases_are_rejected': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join(OsStr::from_bytes(b"in-\xff"));
    let hard = dir.path().join(OsStr::from_bytes(b"hard-\xfe"));
    ::std::fs::write(&input, b"non-UTF-8 input").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    expect_overwrite_error(&input, &input, "input == output, non-UTF-8 name");
    expect_overwrite_error(&input, &hard, "non-UTF-8 hard link");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"non-UTF-8 input", "input bytes");
    ''',
    'relative_spellings_resolve_against_the_current_directory': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let null = File::open("/dev/null").unwrap();
    ::std::fs::write(dir.path().join("in"), b"relative input").unwrap();
    ::std::fs::write(dir.path().join("-in"), b"dash-prefixed input").unwrap();
    ::std::fs::create_dir(dir.path().join("sub")).unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _stdin = StdinGuard::set(Some(null.as_raw_fd()));
    expect_overwrite_error("in", "./sub/../in", "input in, output ./sub/../in");
    expect_overwrite_error("-in", "-in", "input -in, output -in");
    let mut file = opened(call("in", "-"), "output named -");
    let metadata = ::std::fs::symlink_metadata(dir.path().join("-")).unwrap();
    ::std::assert!(metadata.is_file(), "output named -: regular file");
    ::std::assert_eq!(metadata.len(), 0, "output named -: length");
    ::std::assert_eq!(file_identity(&file), identity(dir.path().join("-")), "output named -: handle identity");
    assert_fresh_write_handle(&mut file, "output named -");
    ::std::assert_eq!(::std::fs::read(dir.path().join("in")).unwrap(), b"relative input", "in bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join("-in")).unwrap(), b"dash-prefixed input", "-in bytes");
    ''',
    'open_failure_is_reported_before_the_same_file_check': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let read_only = dir.path().join("read-only");
    let directory = dir.path().join("directory");
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::fs::create_dir(&directory).unwrap();
    expect_open_error(&read_only, &read_only, "Permission denied", "input == output, mode 0444");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "read-only bytes");
    expect_open_error(&directory, &directory, "Is a directory", "input == output, a directory");
    ''',
    'dash_input_compares_standard_input_with_the_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let target = dir.path().join("target");
    let hard = dir.path().join("target-hard-link");
    ::std::fs::write(&target, b"standard input bytes").unwrap();
    ::std::fs::hard_link(&target, &hard).unwrap();
    let reader = File::open(&target).unwrap();
    let _stdin = StdinGuard::set(Some(reader.as_raw_fd()));
    for (label, output) in [("output is standard input", &target), ("output is a hard link of standard input", &hard)] {
        expect_overwrite_error("-", output, label);
        ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"standard input bytes", "{label}: bytes");
        ::std::assert_eq!(descriptor_identity(0), Some(identity(&target)), "{label}: descriptor 0 after the call");
        ::std::assert_eq!(fcntl_value(0, libc::F_GETFL) & libc::O_ACCMODE, libc::O_RDONLY,
            "{label}: descriptor 0 access mode");
    }
    ''',
    'dash_input_with_closed_standard_input_rejects_the_output_reopened_as_descriptor_0': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let output = dir.path().join("output");
    ::std::fs::write(&output, b"output bytes").unwrap();
    let _stdin = StdinGuard::set(None);
    let descriptors = open_fd_count();
    let result = call("-", &output);
    let descriptor_0 = descriptor_identity(0);
    let error = failed(result, "descriptor 0 closed");
    ::std::assert_eq!(error.to_string(), OVERWRITE, "descriptor 0 closed: error text");
    ::std::assert_eq!(descriptor_0, None, "descriptor 0 after the call");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the call");
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"output bytes", "output bytes");
    ''',
    'dash_input_rejects_proc_self_fd_0_as_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let source = dir.path().join("source");
    ::std::fs::write(&source, b"descriptor 0 bytes").unwrap();
    let reader = File::open(&source).unwrap();
    let _stdin = StdinGuard::set(Some(reader.as_raw_fd()));
    expect_overwrite_error("-", "/proc/self/fd/0", "output /proc/self/fd/0");
    ::std::assert_eq!(::std::fs::read(&source).unwrap(), b"descriptor 0 bytes", "bytes");
    ::std::assert_eq!(descriptor_identity(0), Some(identity(&source)), "descriptor 0 after the call");
    ''',
    'dash_input_with_unrelated_standard_input_truncates_the_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let other = dir.path().join("other");
    let output = dir.path().join("output");
    ::std::fs::write(&other, b"other bytes").unwrap();
    let null = File::open("/dev/null").unwrap();
    let regular = File::open(&other).unwrap();
    let (pipe_reader, _pipe_writer) = ::std::io::pipe().unwrap();
    for (label, fd) in [
        ("standard input /dev/null", null.as_raw_fd()),
        ("standard input on another regular file", regular.as_raw_fd()),
        ("standard input on a pipe", pipe_reader.as_raw_fd()),
    ] {
        ::std::fs::write(&output, b"stale output").unwrap();
        let result = {
            let _stdin = StdinGuard::set(Some(fd));
            call("-", &output)
        };
        let mut file = opened(result, label);
        ::std::assert_eq!(::std::fs::metadata(&output).unwrap().len(), 0, "{label}: output length");
        assert_fresh_write_handle(&mut file, label);
    }
    ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"other bytes", "other bytes");
    ''',
    'dash_input_with_null_stdin_rejects_dev_null_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let null_link = dir.path().join("null-link");
    ::std::os::unix::fs::symlink("/dev/null", &null_link).unwrap();
    let null = File::open("/dev/null").unwrap();
    let _stdin = StdinGuard::set(Some(null.as_raw_fd()));
    expect_overwrite_error("-", "/dev/null", "standard input /dev/null, output /dev/null");
    expect_overwrite_error("-", &null_link, "standard input /dev/null, output a link to /dev/null");
    ::std::assert!(::std::fs::symlink_metadata(&null_link).unwrap().file_type().is_symlink(), "link kept");
    ''',
    'dev_null_input_rejects_dev_null_output': r'''
    expect_overwrite_error("/dev/null", "/dev/null", "input /dev/null, output /dev/null");
    ''',
    'missing_or_non_directory_parents_report_exact_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let plain = dir.path().join("plain");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    let entries = listing(dir.path());
    expect_open_error(&input, dir.path().join("missing-parent").join("output"), "No such file or directory", "missing parent");
    expect_open_error(&input, "", "No such file or directory", "empty name");
    expect_open_error(&input, plain.join("output"), "Not a directory", "regular-file parent");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&plain).unwrap(), b"plain bytes", "plain bytes");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'directories_report_is_a_directory': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let sub = dir.path().join("subdirectory");
    let link = dir.path().join("directory-link");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    ::std::os::unix::fs::symlink(&sub, &link).unwrap();
    let entries = listing(dir.path());
    for (label, output) in [("temporary directory", dir.path()), ("subdirectory", sub.as_path()), ("link to a directory", link.as_path())] {
        expect_open_error(&input, output, "Is a directory", label);
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'dangling_and_looping_symlinks_report_exact_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let missing = dir.path().join("missing-target");
    let dangling = dir.path().join("dangling-link");
    let first = dir.path().join("cycle-a");
    let second = dir.path().join("cycle-b");
    let self_loop = dir.path().join("self-loop");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::os::unix::fs::symlink(&missing, &dangling).unwrap();
    ::std::os::unix::fs::symlink(&second, &first).unwrap();
    ::std::os::unix::fs::symlink(&first, &second).unwrap();
    ::std::os::unix::fs::symlink("self-loop", &self_loop).unwrap();
    let entries = listing(dir.path());
    expect_open_error(&input, &dangling, "No such file or directory", "dangling link");
    expect_open_error(&input, &first, "Too many levels of symbolic links", "two-link cycle");
    expect_open_error(&input, &self_loop, "Too many levels of symbolic links", "self-referencing link");
    expect_open_error(&input, self_loop.join("output"), "Too many levels of symbolic links",
        "self-referencing link as a directory component");
    ::std::assert!(::std::fs::symlink_metadata(&missing).is_err(), "dangling target not created");
    ::std::assert_eq!(::std::fs::read_link(&dangling).unwrap(), missing, "dangling link text");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'trailing_slash_names_report_exact_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let existing = dir.path().join("existing");
    let sub = dir.path().join("subdirectory");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let mut new_name = dir.path().join("new").into_os_string();
    new_name.push("/");
    let mut existing_name = existing.clone().into_os_string();
    existing_name.push("/");
    let mut directory_name = sub.clone().into_os_string();
    directory_name.push("/");
    let entries = listing(dir.path());
    expect_open_error(&input, &new_name, "Is a directory", "new name with a trailing slash");
    expect_open_error(&input, &existing_name, "Is a directory", "existing file with a trailing slash");
    expect_open_error(&input, &directory_name, "Is a directory", "existing directory with a trailing slash");
    ::std::assert_eq!(::std::fs::read(&existing).unwrap(), b"existing bytes", "existing bytes");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ''',
    'overlong_names_report_file_name_too_long': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"keep input").unwrap();
    let entries = listing(dir.path());
    expect_open_error(&input, dir.path().join("n".repeat(256)), "File name too long", "256-byte component");
    expect_open_error(&input, padded_path(dir.path(), 4096), "File name too long", "path of 4096 bytes or more");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ''',
    'nul_byte_names_report_the_std_error': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"keep input").unwrap();
    let output = dir.path().join(OsStr::from_bytes(b"output\0invalid"));
    let entries = listing(dir.path());
    expect_open_error(&input, &output, "file name contained an unexpected NUL byte", "interior NUL");
    expect_open_error(&input, OsStr::from_bytes(b"\0"), "file name contained an unexpected NUL byte", "one NUL byte");
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("output")).is_err(), "<dir>/output not created");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'permission_failures_report_permission_denied': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let locked = dir.path().join("read-only-directory");
    let read_only = dir.path().join("read-only-file");
    let no_access = dir.path().join("no-access-file");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::create_dir(&locked).unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::fs::write(&no_access, b"no-access bytes").unwrap();
    set_mode(&no_access, 0o000);
    let _mode = ModeGuard::set(&locked, 0o555);
    let entries = listing(dir.path());
    expect_open_error(&input, locked.join("output"), "Permission denied", "new name in a 0555 directory");
    expect_open_error(&input, &read_only, "Permission denied", "existing 0444 file");
    expect_open_error(&input, &no_access, "Permission denied", "existing 0000 file");
    ::std::assert_eq!(listing(&locked), Vec::<OsString>::new(), "read-only directory entries");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "0444 file bytes");
    ::std::assert_eq!(::std::fs::metadata(&no_access).unwrap().len(), 15, "0000 file length");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'error_names_are_quoted_like_the_original': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let missing = dir.path().join("missing");
    ::std::fs::write(&input, b"keep input").unwrap();
    for name in [
        &b"with space"[..], &b"single'quote"[..], &b"double\"and'single"[..], &b"new\nline"[..],
        &b"tab\there"[..], &b"byte-\xff"[..], &b"\xffab"[..], &b"dollar$sign"[..], &b"back\\slash"[..],
    ] {
        let name = OsStr::from_bytes(name);
        let label = ::std::format!("{name:?}");
        expect_open_error(&input, missing.join(name), "No such file or directory", &label);
    }
    ::std::assert!(::std::fs::symlink_metadata(&missing).is_err(), "missing parent not created");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'socket_outputs_report_no_such_device_or_address': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let socket = dir.path().join("socket");
    ::std::fs::write(&input, b"keep input").unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let _listener = ::std::os::unix::net::UnixListener::bind("socket").unwrap();
    let entries = listing(dir.path());
    expect_open_error(&input, &socket, "No such device or address", "UNIX-domain socket");
    ::std::assert!(::std::fs::symlink_metadata(&socket).unwrap().file_type().is_socket(), "socket kept");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'nonseekable_outputs_are_accepted_and_receive_the_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let fifo = dir.path().join("fifo");
    let null_link = dir.path().join("null-link");
    let zero_link = dir.path().join("zero-link");
    ::std::fs::write(&input, b"keep input").unwrap();
    make_fifo(&fifo);
    ::std::os::unix::fs::symlink("/dev/null", &null_link).unwrap();
    ::std::os::unix::fs::symlink("/dev/zero", &zero_link).unwrap();
    let mut reader = ::std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NONBLOCK).open(&fifo).unwrap();
    let _idle_writer = ::std::fs::OpenOptions::new().write(true).custom_flags(libc::O_NONBLOCK).open(&fifo).unwrap();
    let mut file = opened(call(&input, &fifo), "FIFO with a reader");
    assert_write_only(&file, "FIFO with a reader");
    file.write_all(b"abc").unwrap();
    let mut received = [0u8; 8];
    let count = reader.read(&mut received).unwrap();
    ::std::assert_eq!(&received[..count], b"abc", "FIFO bytes");
    ::std::assert_eq!(reader.read(&mut received).map_err(|error| error.kind()).err(), Some(ErrorKind::WouldBlock),
        "FIFO after the bytes");
    ::std::mem::drop(file);
    ::std::assert!(::std::fs::symlink_metadata(&fifo).unwrap().file_type().is_fifo(), "FIFO kept");
    for (label, output) in [("/dev/null", Path::new("/dev/null")), ("link to /dev/null", null_link.as_path()),
                            ("link to /dev/zero", zero_link.as_path())] {
        let mut file = opened(call(&input, output), label);
        assert_write_only(&file, label);
        file.write_all(b"discarded").unwrap();
    }
    ::std::assert!(::std::fs::symlink_metadata(&null_link).unwrap().file_type().is_symlink(), "/dev/null link kept");
    ::std::assert!(::std::fs::symlink_metadata(&zero_link).unwrap().file_type().is_symlink(), "/dev/zero link kept");
    let mut full = opened(call(&input, "/dev/full"), "/dev/full");
    assert_write_only(&full, "/dev/full");
    ::std::assert_eq!(full.write(b"x").map_err(|error| error.raw_os_error()).err(), Some(Some(libc::ENOSPC)),
        "/dev/full write");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'truncation_errors_other_than_invalid_input_are_reported': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"keep input").unwrap();
    let mut memfd = sealed_memfd(b"sealed content");
    let name = proc_fd_path(&memfd);
    expect_open_error(&input, &name, "Operation not permitted", "memfd sealed against shrinking");
    ::std::assert_eq!(memfd.metadata().unwrap().len(), 14, "memfd length");
    let mut content = Vec::new();
    memfd.seek(SeekFrom::Start(0)).unwrap();
    memfd.read_to_end(&mut content).unwrap();
    ::std::assert_eq!(content, b"sealed content", "memfd bytes");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"keep input", "input bytes");
    ''',
    'long_paths_work_at_buffer_boundaries': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let _cwd = CwdGuard::enter(dir.path());
    ::std::fs::write("input", b"short input").unwrap();
    for length in [255, 256, 383, 384, 385, 511, 512, 513, 1023, 1024, 1025, 4095] {
        let path = nested_path(length);
        let label = ::std::format!("{length}-byte output path");
        ::std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut file = opened(call("input", &path), &label);
        file.write_all(b"round trip").unwrap();
        ::std::mem::drop(file);
        ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"round trip", "{label}: bytes");
        expect_overwrite_error(&path, &path, &::std::format!("{label} as input and output"));
        ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"round trip", "{label}: bytes after the refusal");
        let file = opened(call("input", &path), &label);
        ::std::assert_eq!(file.metadata().unwrap().len(), 0, "{label}: truncated length");
    }
    ::std::assert_eq!(::std::fs::read("input").unwrap(), b"short input", "input bytes");
    ''',
    'long_inputs_are_compared_by_identity': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let _cwd = CwdGuard::enter(dir.path());
    let lengths = [255, 256, 300, 1024];
    for length in lengths {
        let input = nested_path(length);
        ::std::fs::create_dir_all(input.parent().unwrap()).unwrap();
        ::std::fs::write(&input, b"long input").unwrap();
        ::std::fs::hard_link(&input, ::std::format!("hard-link-{length}")).unwrap();
    }
    for length in lengths {
        let label = ::std::format!("{length}-byte input path, distinct output");
        ::std::fs::write("output", b"stale output").unwrap();
        let mut file = opened(call(nested_path(length), "output"), &label);
        ::std::assert_eq!(::std::fs::metadata("output").unwrap().len(), 0, "{label}: output length");
        assert_fresh_write_handle(&mut file, &label);
    }
    for length in lengths {
        let input = nested_path(length);
        expect_overwrite_error(&input, &input, &::std::format!("{length}-byte input path as input and output"));
        expect_overwrite_error(&input, ::std::format!("hard-link-{length}"),
            &::std::format!("{length}-byte input path with a hard-link output"));
        ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"long input", "{length}-byte input bytes");
    }
    ''',
    'calls_leave_descriptors_umask_cwd_environment_and_exit_code_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o027);
    let input = dir.path().join("input");
    let existing = dir.path().join("existing");
    ::std::fs::write(&input, b"keep input").unwrap();
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    let memfd = sealed_memfd(b"sealed content");
    let sealed = proc_fd_path(&memfd);
    let missing = dir.path().join("missing-parent").join("output");
    let before = ProcessSnapshot::take();
    let file = opened(call(&input, dir.path().join("new-output")), "new output");
    ::std::mem::drop(file);
    before.assert_unchanged("new output");
    let file = opened(call(&input, &existing), "existing output");
    ::std::mem::drop(file);
    before.assert_unchanged("existing output");
    let error = failed(call(&input, &input), "same file");
    ::std::assert_eq!(error.to_string(), OVERWRITE, "same file: error text");
    before.assert_unchanged("same file");
    let error = failed(call(&input, &missing), "missing parent");
    assert_text(&error.to_string(), &quoted_error(missing.as_os_str(), "No such file or directory"), "missing parent");
    before.assert_unchanged("missing parent");
    let error = failed(call(&input, &sealed), "sealed memfd");
    assert_text(&error.to_string(), &quoted_error(OsStr::new(&sealed), "Operation not permitted"), "sealed memfd");
    before.assert_unchanged("sealed memfd");
    ''',
    'localized_overwrite_error_names_the_quoted_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let input = dir.path().join("input");
    let alias = dir.path().join("out link");
    ::std::fs::write(&input, b"localized input").unwrap();
    ::std::os::unix::fs::symlink(&input, &alias).unwrap();
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let descriptors = open_fd_count();
    let result = call(&input, &alias);
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let expected = ::uucore::translate!("split-error-would-overwrite-input", "file" => alias.as_os_str().quote());
    let quoted = alias.as_os_str().quote().to_string();
    ::std::assert!(expected.contains(&quoted), "localized text {expected:?} names {quoted}");
    ::std::assert_ne!(expected, OVERWRITE, "localized text");
    let error = failed(result, "localized same file");
    ::std::assert_eq!(error.to_string(), expected, "localized same file: error text");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the call");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"localized input", "input bytes");
    ''',
}
