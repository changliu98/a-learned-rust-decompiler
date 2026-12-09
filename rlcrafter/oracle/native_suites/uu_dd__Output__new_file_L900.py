"""Supplemental cases for uu_dd::Output::new_file."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 30914
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{CString, OsStr, OsString};
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::error::UResult;

/// The F_GETFL bits that the output settings select.
const FLAG_BITS: i32 = ::libc::O_ACCMODE | ::libc::O_APPEND | ::libc::O_NONBLOCK | ::libc::O_DSYNC
    | ::libc::O_SYNC | ::libc::O_NOATIME;
const SEEK_ERROR: &str = "dd-error-failed-to-seek: Illegal seek";
const SEEK_UNWRAP_PANIC: &str = "called `Result::unwrap()` on an `Err` value: TryFromIntError(PosOverflow)";

fn call<'s>(path: impl AsRef<Path>, settings: &'s Settings) -> UResult<Output<'s>> {
    Output::new_file(path.as_ref(), settings)
}

fn opened<'s>(result: UResult<Output<'s>>, label: &str) -> Output<'s> {
    match result {
        Ok(output) => output,
        Err(error) => ::std::panic!("{label}: returned Err: {error}"),
    }
}

/// The error text, after checking the error's exit code and usage flag.
fn failed(result: UResult<Output<'_>>, label: &str) -> String {
    match result {
        Ok(_) => ::std::panic!("{label}: returned Ok"),
        Err(error) => {
            ::std::assert_eq!(error.code(), 1, "{label}: error code");
            ::std::assert!(!error.usage(), "{label}: usage flag");
            error.to_string()
        }
    }
}

fn open_error(message: &str) -> String {
    ::std::format!("dd-error-failed-to-open: {message}")
}

fn expect_error(path: impl AsRef<Path>, settings: &Settings, expected: &str, label: &str) {
    let descriptors = open_fd_count();
    let result = call(path, settings);
    let text = failed(result, label);
    ::std::assert_eq!(text, expected, "{label}: error text");
    ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the call");
}

fn handle<'o>(output: &'o Output<'_>, label: &str) -> &'o File {
    match &output.dst {
        Dest::File(file, _) => file,
        _ => ::std::panic!("{label}: the destination is not Dest::File"),
    }
}

fn density(output: &Output<'_>) -> &'static str {
    match &output.dst {
        Dest::File(_, Density::Sparse) => "sparse",
        Dest::File(_, Density::Dense) => "dense",
        _ => "not Dest::File",
    }
}

fn fcntl_value(file: &File, command: i32) -> i32 {
    let value = unsafe { ::libc::fcntl(file.as_raw_fd(), command) };
    ::std::assert!(value >= 0, "fcntl command {command} failed");
    value
}

fn offset(file: &File) -> u64 {
    let mut handle = file;
    handle.stream_position().unwrap()
}

fn identity(path: &Path) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

/// The returned destination: its settings reference, density, open flags, offset and file.
fn assert_destination(output: &Output<'_>, settings: &Settings, path: &Path, flags: i32, position: u64, label: &str) {
    ::std::assert!(::std::ptr::eq(output.settings, settings), "{label}: settings reference");
    ::std::assert_eq!(density(output), if settings.oconv.sparse { "sparse" } else { "dense" }, "{label}: density");
    let file = handle(output, label);
    ::std::assert_eq!(fcntl_value(file, ::libc::F_GETFL) & FLAG_BITS, flags, "{label}: F_GETFL bits");
    ::std::assert_eq!(fcntl_value(file, ::libc::F_GETFD), ::libc::FD_CLOEXEC, "{label}: F_GETFD");
    ::std::assert_eq!(offset(file), position, "{label}: offset");
    ::std::assert_eq!(file_identity(file), identity(path), "{label}: handle identity");
}

fn write_through(output: &Output<'_>, bytes: &[u8], label: &str) {
    let mut file = handle(output, label);
    file.write_all(bytes).unwrap();
}

fn read_error(output: &Output<'_>, label: &str) -> Option<i32> {
    let mut file = handle(output, label);
    let mut byte = [0u8; 1];
    file.read(&mut byte).err().and_then(|error| error.raw_os_error())
}

fn contents(path: &Path) -> Vec<u8> {
    ::std::fs::read(path).unwrap()
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn mode_of(path: &Path) -> u32 {
    ::std::fs::symlink_metadata(path).unwrap().permissions().mode() & 0o7777
}

fn set_mode(path: &Path, mode: u32) {
    ::std::fs::set_permissions(path, ::std::fs::Permissions::from_mode(mode)).unwrap();
}

fn is_link(path: &Path) -> bool {
    ::std::fs::symlink_metadata(path).unwrap().file_type().is_symlink()
}

/// A FIFO with a non-blocking reader and writer held open, so no open of it waits.
fn held_fifo(path: &Path) -> (File, File) {
    let name = CString::new(path.as_os_str().as_bytes()).unwrap();
    ::std::assert_eq!(unsafe { ::libc::mkfifo(name.as_ptr(), 0o600) }, 0, "mkfifo");
    let reader = OpenOptions::new().read(true).custom_flags(::libc::O_NONBLOCK).open(path).unwrap();
    let writer = OpenOptions::new().write(true).custom_flags(::libc::O_NONBLOCK).open(path).unwrap();
    (reader, writer)
}

/// A memfd holding `bytes`, sealed against shrinking and growing.
fn sealed_memfd(bytes: &[u8]) -> File {
    let fd = unsafe { ::libc::memfd_create(c"rlcrafter-sealed".as_ptr(), ::libc::MFD_ALLOW_SEALING | ::libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    let seals = ::libc::F_SEAL_SHRINK | ::libc::F_SEAL_GROW;
    ::std::assert_eq!(unsafe { ::libc::fcntl(fd, ::libc::F_ADD_SEALS, seals) }, 0, "F_ADD_SEALS");
    file
}

fn memfd_contents(file: &File) -> Vec<u8> {
    let mut handle = file;
    handle.seek(SeekFrom::Start(0)).unwrap();
    let mut bytes = Vec::new();
    handle.read_to_end(&mut bytes).unwrap();
    bytes
}

fn panic_text(payload: ::std::boxed::Box<dyn ::std::any::Any + Send>) -> String {
    match payload.downcast::<String>() {
        Ok(text) => *text,
        Err(payload) => match payload.downcast::<&'static str>() {
            Ok(text) => (*text).to_string(),
            Err(_) => String::from("<a panic payload that is not text>"),
        },
    }
}

struct UmaskGuard(::libc::mode_t);

impl UmaskGuard {
    fn set(mask: ::libc::mode_t) -> Self {
        Self(unsafe { ::libc::umask(mask) })
    }
}

impl Drop for UmaskGuard {
    fn drop(&mut self) {
        unsafe { ::libc::umask(self.0) };
    }
}

struct ModeGuard {
    path: PathBuf,
    mode: u32,
}

impl ModeGuard {
    fn set(path: &Path, mode: u32) -> Self {
        let previous = mode_of(path);
        set_mode(path, mode);
        Self { path: path.to_path_buf(), mode: previous }
    }
}

impl Drop for ModeGuard {
    fn drop(&mut self) {
        let _ = ::std::fs::set_permissions(&self.path, ::std::fs::Permissions::from_mode(self.mode));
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
    'new_names_are_created_empty_with_mode_0666_less_the_umask': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    for mask in [0o000, 0o002, 0o022, 0o077] {
        let path = dir.path().join(::std::format!("new-{mask:03o}"));
        let label = ::std::format!("umask {mask:03o}");
        let descriptors = open_fd_count();
        let result = {
            let _umask = UmaskGuard::set(mask);
            call(&path, &settings)
        };
        let output = opened(result, &label);
        ::std::assert_eq!(open_fd_count(), descriptors + 1, "{label}: open descriptors with the destination");
        let metadata = ::std::fs::symlink_metadata(&path).unwrap();
        ::std::assert!(metadata.is_file(), "{label}: regular file");
        ::std::assert_eq!(metadata.len(), 0, "{label}: length");
        ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o666 & !mask, "{label}: mode");
        assert_destination(&output, &settings, &path, ::libc::O_WRONLY, 0, &label);
        ::std::assert_eq!(read_error(&output, &label), Some(::libc::EBADF), "{label}: read on the handle");
        write_through(&output, b"written", &label);
        ::std::mem::drop(output);
        ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the drop");
        ::std::assert_eq!(contents(&path), b"written", "{label}: bytes written through the handle");
    }
    ''',
    'existing_files_are_truncated_in_place_keeping_inode_mode_and_links': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let path = dir.path().join("existing");
    let sibling = dir.path().join("sibling");
    let write_only = dir.path().join("write-only");
    ::std::fs::write(&path, b"old contents with a long tail").unwrap();
    set_mode(&path, 0o640);
    ::std::fs::hard_link(&path, &sibling).unwrap();
    ::std::fs::write(&write_only, b"write-only contents").unwrap();
    set_mode(&write_only, 0o200);
    let before = identity(&path);
    let write_only_before = identity(&write_only);
    let entries = listing(dir.path());
    let output = opened(call(&path, &settings), "existing mode 0640 file");
    let metadata = ::std::fs::metadata(&path).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "existing mode 0640 file: identity");
    ::std::assert_eq!(metadata.len(), 0, "existing mode 0640 file: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "existing mode 0640 file: mode");
    ::std::assert_eq!(metadata.nlink(), 2, "existing mode 0640 file: links");
    ::std::assert_eq!(::std::fs::metadata(&sibling).unwrap().len(), 0, "hard-link sibling: length");
    assert_destination(&output, &settings, &path, ::libc::O_WRONLY, 0, "existing mode 0640 file");
    write_through(&output, b"new", "existing mode 0640 file");
    ::std::mem::drop(output);
    ::std::assert_eq!(contents(&sibling), b"new", "bytes seen through the hard-link sibling");
    let output = opened(call(&write_only, &settings), "existing mode 0200 file");
    ::std::assert_eq!(identity(&write_only), write_only_before, "existing mode 0200 file: identity");
    ::std::assert_eq!(::std::fs::metadata(&write_only).unwrap().len(), 0, "existing mode 0200 file: length");
    ::std::assert_eq!(mode_of(&write_only), 0o200, "existing mode 0200 file: mode");
    assert_destination(&output, &settings, &write_only, ::libc::O_WRONLY, 0, "existing mode 0200 file");
    ::std::mem::drop(output);
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ''',
    'seek_sets_the_length_and_the_offset_of_truncated_outputs': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let missing = dir.path().join("missing");
    let settings = Settings { seek: 5, ..Settings::default() };
    let output = opened(call(&missing, &settings), "new name, seek=5");
    ::std::assert_eq!(mode_of(&missing), 0o644, "new name, seek=5: mode");
    assert_destination(&output, &settings, &missing, ::libc::O_WRONLY, 5, "new name, seek=5");
    ::std::assert_eq!(contents(&missing), b"\0\0\0\0\0", "new name, seek=5: bytes");
    write_through(&output, b"XY", "new name, seek=5");
    ::std::assert_eq!(contents(&missing), b"\0\0\0\0\0XY", "new name, seek=5: bytes after a write");
    let scenarios: [(&str, &[u8], u64, &[u8]); 5] = [
        ("10-byte file, seek=4", b"0123456789", 4, b"0123XY"),
        ("10-byte file, seek=10", b"0123456789", 10, b"0123456789XY"),
        ("10-byte file, seek=13", b"0123456789", 13, b"0123456789\0\0\0XY"),
        ("empty file, seek=3", b"", 3, b"\0\0\0XY"),
        ("1-byte file, seek=1", b"z", 1, b"zXY"),
    ];
    for (index, (label, initial, seek, expected)) in scenarios.into_iter().enumerate() {
        let path = dir.path().join(::std::format!("existing-{index}"));
        ::std::fs::write(&path, initial).unwrap();
        let before = identity(&path);
        let settings = Settings { seek, ..Settings::default() };
        let output = opened(call(&path, &settings), label);
        ::std::assert_eq!(identity(&path), before, "{label}: identity");
        ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), seek, "{label}: length");
        ::std::assert_eq!(contents(&path)[..], expected[..expected.len() - 2], "{label}: bytes");
        assert_destination(&output, &settings, &path, ::libc::O_WRONLY, seek, label);
        write_through(&output, b"XY", label);
        ::std::assert_eq!(contents(&path), expected, "{label}: bytes after a write");
    }
    ''',
    'notrunc_keeps_the_bytes_and_seeks_past_them': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let missing = dir.path().join("missing");
    let settings = Settings {
        seek: 3,
        oconv: OConvFlags { notrunc: true, ..OConvFlags::default() },
        ..Settings::default()
    };
    let output = opened(call(&missing, &settings), "new name, notrunc, seek=3");
    ::std::assert_eq!(::std::fs::metadata(&missing).unwrap().len(), 0, "new name, notrunc, seek=3: length");
    ::std::assert_eq!(mode_of(&missing), 0o644, "new name, notrunc, seek=3: mode");
    assert_destination(&output, &settings, &missing, ::libc::O_WRONLY, 3, "new name, notrunc, seek=3");
    write_through(&output, b"XY", "new name, notrunc, seek=3");
    ::std::assert_eq!(contents(&missing), b"\0\0\0XY", "new name, notrunc, seek=3: bytes after a write");
    let scenarios: [(&str, &[u8], u64, &[u8]); 4] = [
        ("10-byte file, notrunc, seek=0", b"0123456789", 0, b"XY23456789"),
        ("10-byte file, notrunc, seek=4", b"0123456789", 4, b"0123XY6789"),
        ("10-byte file, notrunc, seek=10", b"0123456789", 10, b"0123456789XY"),
        ("4-byte file, notrunc, seek=7", b"0123", 7, b"0123\0\0\0XY"),
    ];
    for (index, (label, initial, seek, expected)) in scenarios.into_iter().enumerate() {
        let path = dir.path().join(::std::format!("existing-{index}"));
        ::std::fs::write(&path, initial).unwrap();
        set_mode(&path, 0o640);
        let before = identity(&path);
        let settings = Settings {
            seek,
            oconv: OConvFlags { notrunc: true, ..OConvFlags::default() },
            ..Settings::default()
        };
        let output = opened(call(&path, &settings), label);
        ::std::assert_eq!(identity(&path), before, "{label}: identity");
        ::std::assert_eq!(contents(&path), initial, "{label}: bytes");
        ::std::assert_eq!(mode_of(&path), 0o640, "{label}: mode");
        assert_destination(&output, &settings, &path, ::libc::O_WRONLY, seek, label);
        write_through(&output, b"XY", label);
        ::std::assert_eq!(contents(&path), expected, "{label}: bytes after a write");
    }
    ''',
    'sparse_selects_the_sparse_density_with_or_without_truncation': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let scenarios: [(&str, bool, bool, &[u8]); 4] = [
        ("sparse, seek=2", true, false, b"ab"),
        ("sparse, notrunc, seek=2", true, true, b"abcdef"),
        ("dense, seek=2", false, false, b"ab"),
        ("dense, notrunc, seek=2", false, true, b"abcdef"),
    ];
    for (index, (label, sparse, notrunc, expected)) in scenarios.into_iter().enumerate() {
        let path = dir.path().join(::std::format!("output-{index}"));
        ::std::fs::write(&path, b"abcdef").unwrap();
        let settings = Settings {
            seek: 2,
            oconv: OConvFlags { sparse, notrunc, ..OConvFlags::default() },
            ..Settings::default()
        };
        let output = opened(call(&path, &settings), label);
        ::std::assert_eq!(density(&output), if sparse { "sparse" } else { "dense" }, "{label}: density");
        assert_destination(&output, &settings, &path, ::libc::O_WRONLY, 2, label);
        ::std::assert_eq!(contents(&path), expected, "{label}: bytes");
    }
    let fresh = dir.path().join("fresh");
    let settings = Settings { oconv: OConvFlags { sparse: true, ..OConvFlags::default() }, ..Settings::default() };
    let output = opened(call(&fresh, &settings), "sparse, new name");
    ::std::assert_eq!(density(&output), "sparse", "sparse, new name: density");
    assert_destination(&output, &settings, &fresh, ::libc::O_WRONLY, 0, "sparse, new name");
    ::std::assert_eq!(mode_of(&fresh), 0o644, "sparse, new name: mode");
    ''',
    'excl_creates_new_names_and_refuses_every_existing_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let settings = Settings { oconv: OConvFlags { excl: true, ..OConvFlags::default() }, ..Settings::default() };
    let fresh = dir.path().join("fresh");
    let output = opened(call(&fresh, &settings), "excl, new name");
    let metadata = ::std::fs::symlink_metadata(&fresh).unwrap();
    ::std::assert!(metadata.is_file(), "excl, new name: regular file");
    ::std::assert_eq!(metadata.len(), 0, "excl, new name: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "excl, new name: mode");
    assert_destination(&output, &settings, &fresh, ::libc::O_WRONLY, 0, "excl, new name");
    ::std::mem::drop(output);
    let seeking = Settings { seek: 3, oconv: OConvFlags { excl: true, ..OConvFlags::default() }, ..Settings::default() };
    let spaced = dir.path().join("fresh with seek");
    let output = opened(call(&spaced, &seeking), "excl, new name, seek=3");
    assert_destination(&output, &seeking, &spaced, ::libc::O_WRONLY, 3, "excl, new name, seek=3");
    ::std::assert_eq!(contents(&spaced), b"\0\0\0", "excl, new name, seek=3: bytes");
    ::std::mem::drop(output);
    let existing = dir.path().join("existing");
    let target = dir.path().join("link-target");
    let dangling = dir.path().join("dangling");
    let linked = dir.path().join("linked");
    let sub = dir.path().join("sub");
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    ::std::fs::write(&target, b"target bytes").unwrap();
    ::std::os::unix::fs::symlink("never-created", &dangling).unwrap();
    ::std::os::unix::fs::symlink("link-target", &linked).unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let entries = listing(dir.path());
    let refused = open_error("Already exists");
    for (label, path) in [("excl, existing file", &existing), ("excl, dangling link", &dangling),
                          ("excl, link to a file", &linked), ("excl, directory", &sub)] {
        expect_error(path, &settings, &refused, label);
    }
    ::std::assert_eq!(contents(&existing), b"existing bytes", "existing bytes");
    ::std::assert_eq!(contents(&target), b"target bytes", "link target bytes");
    ::std::assert!(is_link(&dangling), "dangling link kept");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ''',
    'excl_with_nocreat_still_creates_new_names_exclusively': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let settings = Settings {
        oconv: OConvFlags { excl: true, nocreat: true, ..OConvFlags::default() },
        ..Settings::default()
    };
    let fresh = dir.path().join("fresh");
    let output = opened(call(&fresh, &settings), "excl and nocreat, new name");
    let metadata = ::std::fs::symlink_metadata(&fresh).unwrap();
    ::std::assert!(metadata.is_file(), "excl and nocreat, new name: regular file");
    ::std::assert_eq!(metadata.len(), 0, "excl and nocreat, new name: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "excl and nocreat, new name: mode");
    assert_destination(&output, &settings, &fresh, ::libc::O_WRONLY, 0, "excl and nocreat, new name");
    ::std::mem::drop(output);
    let existing = dir.path().join("existing");
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    expect_error(&existing, &settings, &open_error("Already exists"), "excl and nocreat, existing file");
    ::std::assert_eq!(contents(&existing), b"existing bytes", "existing bytes");
    ''',
    'nocreat_opens_existing_names_and_rejects_missing_ones': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings {
        seek: 2,
        oconv: OConvFlags { nocreat: true, ..OConvFlags::default() },
        ..Settings::default()
    };
    let existing = dir.path().join("existing");
    let target = dir.path().join("target");
    let link = dir.path().join("link");
    let dangling = dir.path().join("dangling");
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    ::std::fs::write(&target, b"target bytes").unwrap();
    ::std::os::unix::fs::symlink("target", &link).unwrap();
    ::std::os::unix::fs::symlink("never-created", &dangling).unwrap();
    let output = opened(call(&existing, &settings), "nocreat, seek=2, existing file");
    assert_destination(&output, &settings, &existing, ::libc::O_WRONLY, 2, "nocreat, seek=2, existing file");
    ::std::assert_eq!(contents(&existing), b"ex", "nocreat, seek=2, existing file: bytes");
    ::std::mem::drop(output);
    let output = opened(call(&link, &settings), "nocreat, seek=2, link to a file");
    assert_destination(&output, &settings, &target, ::libc::O_WRONLY, 2, "nocreat, seek=2, link to a file");
    ::std::assert_eq!(contents(&target), b"ta", "nocreat, seek=2, link to a file: target bytes");
    ::std::assert!(is_link(&link), "link kept");
    ::std::mem::drop(output);
    let entries = listing(dir.path());
    let missing = open_error("No such file or directory");
    expect_error(dir.path().join("missing"), &settings, &missing, "nocreat, missing name");
    expect_error(&dangling, &settings, &missing, "nocreat, dangling link");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ''',
    'append_adds_o_append_and_keeps_the_truncation_rules': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let append = ::libc::O_WRONLY | ::libc::O_APPEND;
    let scenarios: [(&str, u64, bool, &[u8], &[u8]); 3] = [
        ("append, 6-byte file", 0, false, b"", b"XY"),
        ("append, 6-byte file, seek=3", 3, false, b"abc", b"abcXY"),
        ("append, 6-byte file, notrunc, seek=2", 2, true, b"abcdef", b"abcdefXY"),
    ];
    for (index, (label, seek, notrunc, kept, expected)) in scenarios.into_iter().enumerate() {
        let path = dir.path().join(::std::format!("output-{index}"));
        ::std::fs::write(&path, b"abcdef").unwrap();
        let settings = Settings {
            seek,
            oconv: OConvFlags { notrunc, ..OConvFlags::default() },
            oflags: OFlags { append: true, ..OFlags::default() },
            ..Settings::default()
        };
        let output = opened(call(&path, &settings), label);
        ::std::assert_eq!(contents(&path), kept, "{label}: bytes after the call");
        assert_destination(&output, &settings, &path, append, seek, label);
        write_through(&output, b"XY", label);
        ::std::assert_eq!(contents(&path), expected, "{label}: bytes after a write");
    }
    let fresh = dir.path().join("fresh");
    let settings = Settings { oflags: OFlags { append: true, ..OFlags::default() }, ..Settings::default() };
    let output = opened(call(&fresh, &settings), "append, new name");
    ::std::assert_eq!(mode_of(&fresh), 0o644, "append, new name: mode");
    assert_destination(&output, &settings, &fresh, append, 0, "append, new name");
    ''',
    'output_flags_reach_the_open_file_description': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("output");
    let scenarios: [(&str, OFlags, i32); 9] = [
        ("dsync", OFlags { dsync: true, ..OFlags::default() }, ::libc::O_WRONLY | ::libc::O_DSYNC),
        ("sync", OFlags { sync: true, ..OFlags::default() }, ::libc::O_WRONLY | ::libc::O_SYNC),
        ("nonblock", OFlags { nonblock: true, ..OFlags::default() }, ::libc::O_WRONLY | ::libc::O_NONBLOCK),
        ("noatime", OFlags { noatime: true, ..OFlags::default() }, ::libc::O_WRONLY | ::libc::O_NOATIME),
        ("noctty", OFlags { noctty: true, ..OFlags::default() }, ::libc::O_WRONLY),
        ("nofollow, regular file", OFlags { nofollow: true, ..OFlags::default() }, ::libc::O_WRONLY),
        ("cio, nocache, nolinks, binary, text, seek_bytes",
         OFlags { cio: true, nocache: true, nolinks: true, binary: true, text: true, seek_bytes: true, ..OFlags::default() },
         ::libc::O_WRONLY),
        ("dsync, nonblock, noatime, append",
         OFlags { dsync: true, nonblock: true, noatime: true, append: true, ..OFlags::default() },
         ::libc::O_WRONLY | ::libc::O_DSYNC | ::libc::O_NONBLOCK | ::libc::O_NOATIME | ::libc::O_APPEND),
        ("sync, dsync", OFlags { sync: true, dsync: true, ..OFlags::default() }, ::libc::O_WRONLY | ::libc::O_SYNC),
    ];
    for (label, oflags, expected) in scenarios {
        ::std::fs::write(&path, b"stale").unwrap();
        let settings = Settings { oflags, ..Settings::default() };
        let output = opened(call(&path, &settings), label);
        ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 0, "{label}: length");
        assert_destination(&output, &settings, &path, expected, 0, label);
    }
    ''',
    'nofollow_refuses_only_a_final_symbolic_link': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { oflags: OFlags { nofollow: true, ..OFlags::default() }, ..Settings::default() };
    let target = dir.path().join("target");
    let link = dir.path().join("link");
    let dangling = dir.path().join("dangling");
    let real = dir.path().join("real");
    let alias = dir.path().join("alias");
    ::std::fs::write(&target, b"target bytes").unwrap();
    ::std::os::unix::fs::symlink("target", &link).unwrap();
    ::std::os::unix::fs::symlink("never-created", &dangling).unwrap();
    ::std::fs::create_dir(&real).unwrap();
    ::std::fs::write(real.join("inner"), b"inner bytes").unwrap();
    ::std::os::unix::fs::symlink("real", &alias).unwrap();
    let entries = listing(dir.path());
    let looped = open_error("Too many levels of symbolic links");
    expect_error(&link, &settings, &looped, "nofollow, link to a file");
    expect_error(&dangling, &settings, &looped, "nofollow, dangling link");
    ::std::assert_eq!(contents(&target), b"target bytes", "link target bytes");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    let output = opened(call(alias.join("inner"), &settings), "nofollow, file below a linked directory");
    assert_destination(&output, &settings, &real.join("inner"), ::libc::O_WRONLY, 0, "nofollow, file below a linked directory");
    ::std::assert_eq!(contents(&real.join("inner")), b"", "nofollow, file below a linked directory: bytes");
    ''',
    'directory_flag_with_nocreat_reports_the_type_of_the_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings {
        oconv: OConvFlags { nocreat: true, ..OConvFlags::default() },
        oflags: OFlags { directory: true, ..OFlags::default() },
        ..Settings::default()
    };
    let plain = dir.path().join("plain");
    let sub = dir.path().join("sub");
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let entries = listing(dir.path());
    expect_error(&plain, &settings, &open_error("Not a directory"), "directory flag, nocreat, regular file");
    expect_error(&sub, &settings, &open_error("Is a directory"), "directory flag, nocreat, directory");
    expect_error(dir.path().join("missing"), &settings, &open_error("No such file or directory"),
        "directory flag, nocreat, missing name");
    ::std::assert_eq!(contents(&plain), b"plain bytes", "regular file bytes");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ''',
    'symbolic_links_are_followed_and_dangling_links_create_their_target': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let settings = Settings::default();
    let target = dir.path().join("target");
    let link = dir.path().join("link");
    let chain = dir.path().join("chain");
    let dangling = dir.path().join("dangling");
    let created = dir.path().join("created-target");
    ::std::os::unix::fs::symlink("target", &link).unwrap();
    ::std::os::unix::fs::symlink("link", &chain).unwrap();
    ::std::os::unix::fs::symlink("created-target", &dangling).unwrap();
    for (label, path) in [("link to a file", &link), ("chain of two links", &chain)] {
        ::std::fs::write(&target, b"target bytes").unwrap();
        let before = identity(&target);
        let output = opened(call(path, &settings), label);
        ::std::assert_eq!(identity(&target), before, "{label}: target identity");
        ::std::assert_eq!(::std::fs::metadata(&target).unwrap().len(), 0, "{label}: target length");
        ::std::assert!(is_link(path), "{label}: still a link");
        assert_destination(&output, &settings, &target, ::libc::O_WRONLY, 0, label);
    }
    let output = opened(call(&dangling, &settings), "dangling link");
    let metadata = ::std::fs::symlink_metadata(&created).unwrap();
    ::std::assert!(metadata.is_file(), "dangling link: target file type");
    ::std::assert_eq!(metadata.len(), 0, "dangling link: target length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "dangling link: target mode");
    ::std::assert!(is_link(&dangling), "dangling link kept");
    assert_destination(&output, &settings, &created, ::libc::O_WRONLY, 0, "dangling link");
    ''',
    'open_failures_report_the_failed_to_open_context': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let settings = Settings::default();
    let plain = dir.path().join("plain");
    let read_only = dir.path().join("read-only");
    let sub = dir.path().join("sub");
    let locked = dir.path().join("locked");
    let looped = dir.path().join("loop");
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::fs::create_dir(&sub).unwrap();
    ::std::fs::create_dir(&locked).unwrap();
    ::std::os::unix::fs::symlink("loop", &looped).unwrap();
    let _locked = ModeGuard::set(&locked, 0o555);
    let mut trailing = dir.path().join("new").into_os_string();
    trailing.push("/");
    let entries = listing(dir.path());
    let cases: [(&str, OsString, &str); 10] = [
        ("directory", sub.clone().into_os_string(), "Is a directory"),
        ("missing parent", dir.path().join("missing").join("output").into_os_string(), "No such file or directory"),
        ("regular-file parent", plain.join("output").into_os_string(), "Not a directory"),
        ("mode 0444 file", read_only.clone().into_os_string(), "Permission denied"),
        ("new name in a mode 0555 directory", locked.join("output").into_os_string(), "Permission denied"),
        ("new name with a trailing slash", trailing, "Is a directory"),
        ("empty name", OsString::new(), "No such file or directory"),
        ("interior NUL", OsStr::from_bytes(b"out\0put").to_os_string(), "file name contained an unexpected NUL byte"),
        ("256-byte component", dir.path().join("n".repeat(256)).into_os_string(), "File name too long"),
        ("self-referencing link", looped.clone().into_os_string(), "Too many levels of symbolic links"),
    ];
    for (label, path, message) in &cases {
        expect_error(path, &settings, &open_error(message), label);
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ::std::assert_eq!(listing(&locked), Vec::<OsString>::new(), "mode 0555 directory entries");
    ::std::assert_eq!(contents(&plain), b"plain bytes", "plain bytes");
    ::std::assert_eq!(contents(&read_only), b"read-only bytes", "mode 0444 file bytes");
    ''',
    'fifo_outputs_fail_to_seek_and_close_their_descriptor': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let fifo = dir.path().join("fifo");
    let (mut reader, _writer) = held_fifo(&fifo);
    let scenarios: [(&str, Settings); 3] = [
        ("FIFO, default settings", Settings::default()),
        ("FIFO, seek=3", Settings { seek: 3, ..Settings::default() }),
        ("FIFO, notrunc", Settings { oconv: OConvFlags { notrunc: true, ..OConvFlags::default() }, ..Settings::default() }),
    ];
    for (label, settings) in &scenarios {
        expect_error(&fifo, settings, SEEK_ERROR, label);
    }
    let mut byte = [0u8; 1];
    ::std::assert_eq!(reader.read(&mut byte).map_err(|error| error.kind()).err(), Some(ErrorKind::WouldBlock),
        "FIFO holds no bytes");
    ::std::assert!(::std::fs::symlink_metadata(&fifo).unwrap().file_type().is_fifo(), "FIFO kept");
    ''',
    'set_len_failures_are_ignored_for_a_sealed_regular_file': r'''
    let memfd = sealed_memfd(b"sealed content");
    let name = PathBuf::from(::std::format!("/proc/self/fd/{}", memfd.as_raw_fd()));
    for seek in [0u64, 3, 14, 20] {
        let label = ::std::format!("14-byte file sealed against shrinking and growing, seek={seek}");
        let settings = Settings { seek, ..Settings::default() };
        let output = opened(call(&name, &settings), &label);
        ::std::assert_eq!(memfd.metadata().unwrap().len(), 14, "{label}: length");
        assert_destination(&output, &settings, &name, ::libc::O_WRONLY, seek, &label);
    }
    ::std::assert_eq!(memfd_contents(&memfd), b"sealed content", "sealed bytes");
    ''',
    'seek_offsets_past_i64_max_panic_after_the_open': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let existing = dir.path().join("existing");
    let fresh = dir.path().join("fresh");
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    let scenarios: [(&str, &PathBuf, u64, bool); 3] = [
        ("existing file, seek=2^63", &existing, 1 << 63, false),
        ("existing file, notrunc, seek=u64::MAX", &existing, u64::MAX, true),
        ("new name, seek=u64::MAX", &fresh, u64::MAX, false),
    ];
    for (label, path, seek, notrunc) in scenarios {
        let settings = Settings { seek, oconv: OConvFlags { notrunc, ..OConvFlags::default() }, ..Settings::default() };
        let descriptors = open_fd_count();
        let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| call(path, &settings).is_ok()));
        let message = match outcome {
            Ok(ok) => ::std::panic!("{label}: returned without a panic (Ok: {ok})"),
            Err(payload) => panic_text(payload),
        };
        ::std::assert_eq!(message, SEEK_UNWRAP_PANIC, "{label}: panic message");
        ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the panic");
    }
    ::std::assert_eq!(contents(&existing), b"existing bytes", "existing bytes");
    let metadata = ::std::fs::symlink_metadata(&fresh).unwrap();
    ::std::assert!(metadata.is_file(), "new name: regular file");
    ::std::assert_eq!(metadata.len(), 0, "new name: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "new name: mode");
    ''',
    'localized_errors_name_the_quoted_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let missing = dir.path().join("missing directory").join("out file");
    let fifo = dir.path().join("fifo");
    let (_reader, _writer) = held_fifo(&fifo);
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let descriptors = open_fd_count();
    let missing_result = call(&missing, &settings);
    let fifo_result = call(&fifo, &settings);
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    let context = ::uucore::translate!("dd-error-failed-to-open", "path" => missing.quote());
    ::std::assert_eq!(context, ::std::format!("failed to open {}", missing.quote()), "localized open context");
    ::std::assert_eq!(failed(missing_result, "localized, missing parent"),
        ::std::format!("{context}: No such file or directory"), "localized, missing parent: error text");
    ::std::assert_eq!(failed(fifo_result, "localized, FIFO"), "failed to seek in output file: Illegal seek",
        "localized, FIFO: error text");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the calls");
    ''',
    'non_utf8_names_are_created_with_their_exact_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o022);
    let settings = Settings::default();
    for name in [&b"out-\xff"[..], &b"\xfe\xff"[..], &b"line\nbreak"[..]] {
        let name = OsStr::from_bytes(name);
        let path = dir.path().join(name);
        let label = ::std::format!("{name:?}");
        let mut expected = listing(dir.path());
        let output = opened(call(&path, &settings), &label);
        assert_destination(&output, &settings, &path, ::libc::O_WRONLY, 0, &label);
        write_through(&output, b"bytes", &label);
        expected.push(name.to_os_string());
        expected.sort();
        ::std::assert_eq!(listing(dir.path()), expected, "{label}: directory entries");
        ::std::assert_eq!(contents(&path), b"bytes", "{label}: bytes");
        ::std::assert_eq!(mode_of(&path), 0o644, "{label}: mode");
    }
    ''',
}
