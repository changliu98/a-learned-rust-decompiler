"""Supplemental cases for uu_split::OutFiles::instantiate_writer."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 36438
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::{MetadataExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::libc;

const OVERWRITE: &str = "split-error-would-overwrite-input";
const REOPEN: &str = "split-error-unable-to-reopen-file";
const LIMIT: &str = "split-error-file-descriptor-limit";
const KERNEL_O_LARGEFILE: i32 = 0o100000;

/// Settings parsed from `split INPUT unused-prefix-`, with `filter` as their filter command.
fn settings_for(input: &Path, filter: Option<&str>) -> Settings {
    let args = [OsString::from("split"), input.as_os_str().to_os_string(), OsString::from("unused-prefix-")];
    let matches = uu_app().try_get_matches_from(args).unwrap();
    let mut settings = Settings::from(&matches, None).unwrap();
    settings.filter = filter.map(String::from);
    settings
}

fn call(files: &mut OutFiles, index: usize, settings: &Settings) -> UResult<*const Writer> {
    files.instantiate_writer(index, settings).map(|writer| writer as *const Writer)
}

fn part(dir: &Path, suffix: &str) -> PathBuf {
    dir.join(::std::format!("part-{suffix}"))
}

fn entry(path: &Path, maybe_writer: Option<Writer>, is_new: bool) -> OutFile {
    OutFile { filename: path.as_os_str().to_os_string(), maybe_writer, is_new }
}

/// A file writer on `path`, created or truncated, holding `bytes` and positioned after them.
fn open_writer(path: &Path, bytes: &[u8]) -> Writer {
    let mut file = File::create(path).unwrap();
    file.write_all(bytes).unwrap();
    Writer::File(file)
}

fn write_to(files: &mut OutFiles, index: usize, bytes: &[u8]) {
    files[index].maybe_writer.as_mut().unwrap().write_all(bytes).unwrap();
}

/// Whether each output file has a writer, and whether it is new.
fn states(files: &OutFiles) -> Vec<(bool, bool)> {
    files.iter().map(|file| (file.maybe_writer.is_some(), file.is_new)).collect()
}

fn stored(files: &OutFiles, index: usize) -> Option<*const Writer> {
    files[index].maybe_writer.as_ref().map(|writer| writer as *const Writer)
}

fn stored_file<'a>(files: &'a OutFiles, index: usize, label: &str) -> &'a File {
    match files[index].maybe_writer.as_ref() {
        Some(Writer::File(file)) => file,
        Some(Writer::Filter(_)) => ::std::panic!("{label}: filter writer"),
        None => ::std::panic!("{label}: no writer"),
    }
}

fn instantiated(result: UResult<*const Writer>, label: &str) -> *const Writer {
    match result {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

/// The text of the returned error, whose exit code must be 1.
fn refused(result: UResult<*const Writer>, label: &str) -> String {
    match result {
        Ok(_) => ::std::panic!("{label}: returned a writer"),
        Err(error) => {
            ::std::assert_eq!(::uucore::error::UError::code(&*error), 1, "{label}: exit code");
            error.to_string()
        }
    }
}

/// The line `uucore::show_error!` prints for `message`.
fn error_line(message: &str) -> String {
    ::std::format!("{}: {}\n", ::uucore::util_name(), message)
}

fn quoted_error(name: impl AsRef<OsStr>, strerror: &str) -> String {
    ::std::format!("{}: {}", name.as_ref().quote(), strerror)
}

fn status_flags(file: &File) -> i32 {
    let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
    ::std::assert!(flags >= 0, "fcntl F_GETFL");
    flags & !KERNEL_O_LARGEFILE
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

fn with_entry(mut names: Vec<OsString>, name: impl AsRef<OsStr>) -> Vec<OsString> {
    names.push(name.as_ref().to_os_string());
    names.sort();
    names
}

fn open_descriptors() -> Vec<i32> {
    ::std::fs::read_dir("/proc/self/fd").unwrap()
        .map(|entry| entry.unwrap().file_name().to_str().unwrap().parse::<i32>().unwrap())
        .collect()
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

/// Sends descriptor 2 to a new file at `path` until finished or dropped.
struct StderrCapture {
    saved: i32,
    file: File,
}

impl StderrCapture {
    fn start(path: &Path) -> Self {
        let file = ::std::fs::OpenOptions::new().read(true).write(true).create_new(true).open(path).unwrap();
        let saved = unsafe { libc::dup(2) };
        ::std::assert!(saved >= 0, "dup(2)");
        ::std::assert!(unsafe { libc::dup2(file.as_raw_fd(), 2) } == 2, "dup2 onto descriptor 2");
        Self { saved, file }
    }

    fn restore(&mut self) {
        if self.saved >= 0 {
            unsafe {
                libc::dup2(self.saved, 2);
                libc::close(self.saved);
            }
            self.saved = -1;
        }
    }

    /// Restores descriptor 2 and returns what was written to it.
    fn finish(mut self) -> String {
        self.restore();
        let mut text = String::new();
        self.file.seek(SeekFrom::Start(0)).unwrap();
        self.file.read_to_string(&mut text).unwrap();
        text
    }
}

impl Drop for StderrCapture {
    fn drop(&mut self) {
        self.restore();
    }
}

/// Until dropped: every descriptor below the soft RLIMIT_NOFILE is open, so opening
/// another fails with EMFILE until one of them is closed.
struct DescriptorLimit {
    previous: libc::rlimit,
    held: Vec<OwnedFd>,
}

impl DescriptorLimit {
    fn exhaust() -> Self {
        let mut previous = libc::rlimit { rlim_cur: 0, rlim_max: 0 };
        ::std::assert_eq!(unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut previous) }, 0, "getrlimit");
        let highest = open_descriptors().into_iter().max().unwrap();
        let mut held = Vec::new();
        let lowest_free = loop {
            let fd = unsafe { libc::fcntl(2, libc::F_DUPFD_CLOEXEC, 0) };
            ::std::assert!(fd >= 0, "F_DUPFD_CLOEXEC");
            let owned = unsafe { OwnedFd::from_raw_fd(fd) };
            if fd > highest {
                ::std::mem::drop(owned);
                break fd;
            }
            held.push(owned);
        };
        let lowered = libc::rlimit { rlim_cur: lowest_free as libc::rlim_t, rlim_max: previous.rlim_max };
        ::std::assert_eq!(unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &lowered) }, 0, "setrlimit");
        Self { previous, held }
    }
}

impl Drop for DescriptorLimit {
    fn drop(&mut self) {
        unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &self.previous) };
        self.held.clear();
    }
}
'''
CASES = {
    'a_new_entry_creates_its_file_and_keeps_the_writer': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let paths = [part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac")];
    let mut files: OutFiles = paths.iter().map(|path| entry(path, None, true)).collect();
    let before = listing(dir.path());
    let result = {
        let _umask = UmaskGuard::set(0o022);
        call(&mut files, 1, &settings)
    };
    let pointer = instantiated(result, "entry 1, new, no file");
    ::std::assert_eq!(stored(&files, 1), Some(pointer), "returned writer is entry 1's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true), (true, true), (false, true)], "writers and is_new");
    ::std::assert_eq!(listing(dir.path()), with_entry(before, "part-ab"), "directory entries");
    let file = stored_file(&files, 1, "entry 1");
    ::std::assert_eq!(file_identity(file), identity(&paths[1]), "entry 1: handle identity");
    ::std::assert_eq!(status_flags(file), libc::O_WRONLY, "entry 1: F_GETFL without O_LARGEFILE");
    let metadata = ::std::fs::metadata(&paths[1]).unwrap();
    ::std::assert_eq!(metadata.len(), 0, "entry 1: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "entry 1: mode");
    write_to(&mut files, 1, b"chunk b");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&paths[1]).unwrap(), b"chunk b", "entry 1: bytes");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'a_new_entry_truncates_its_existing_file_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let path = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&path, b"stale bytes").unwrap();
    ::std::fs::set_permissions(&path, ::std::fs::Permissions::from_mode(0o640)).unwrap();
    let settings = settings_for(&input, None);
    let before = identity(&path);
    let mut files = ::std::vec![entry(&path, None, true)];
    let pointer = instantiated(call(&mut files, 0, &settings), "existing file, new");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true)], "writers and is_new");
    let metadata = ::std::fs::metadata(&path).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "file identity");
    ::std::assert_eq!(metadata.len(), 0, "length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "mode");
    let mut handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(file_identity(handle), before, "handle identity");
    ::std::assert_eq!(status_flags(handle), libc::O_WRONLY, "F_GETFL without O_LARGEFILE");
    handle.write_all(b"abcdef").unwrap();
    handle.seek(SeekFrom::Start(2)).unwrap();
    handle.write_all(b"Z").unwrap();
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abZdef", "bytes after write, seek to 2 and write");
    ''',
    'an_entry_that_is_not_new_is_reopened_for_appending': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let path = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&path, b"first ").unwrap();
    let settings = settings_for(&input, None);
    let before = identity(&path);
    let mut files = ::std::vec![entry(&path, None, false)];
    let pointer = instantiated(call(&mut files, 0, &settings), "existing file, not new");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, false)], "writers and is_new");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 6, "length");
    let handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(file_identity(handle), before, "handle identity");
    ::std::assert_eq!(status_flags(handle), libc::O_WRONLY | libc::O_APPEND, "F_GETFL without O_LARGEFILE");
    write_to(&mut files, 0, b"second");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"first second", "bytes");
    ''',
    'an_open_writer_is_replaced_by_a_fresh_one': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let aa = part(dir.path(), "aa");
    let ab = part(dir.path(), "ab");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"abc")), true), entry(&ab, Some(open_writer(&ab, b"xyz")), false)];
    let descriptors = open_descriptors().len();
    let pointer = instantiated(call(&mut files, 0, &settings), "entry 0, new, open writer");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(open_descriptors().len(), descriptors, "open descriptors after replacing entry 0's writer");
    ::std::assert_eq!(::std::fs::metadata(&aa).unwrap().len(), 0, "entry 0: length");
    let mut handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(handle.stream_position().unwrap(), 0, "entry 0: offset");
    ::std::assert_eq!(status_flags(handle), libc::O_WRONLY, "entry 0: F_GETFL without O_LARGEFILE");
    let pointer = instantiated(call(&mut files, 1, &settings), "entry 1, not new, open writer");
    ::std::assert_eq!(stored(&files, 1), Some(pointer), "returned writer is entry 1's writer");
    ::std::assert_eq!(open_descriptors().len(), descriptors, "open descriptors after replacing entry 1's writer");
    ::std::assert_eq!(status_flags(stored_file(&files, 1, "entry 1")), libc::O_WRONLY | libc::O_APPEND,
        "entry 1: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(::std::fs::read(&ab).unwrap(), b"xyz", "entry 1: bytes");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (true, false)], "writers and is_new");
    write_to(&mut files, 0, b"A");
    write_to(&mut files, 1, b"B");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"A", "entry 0: bytes at the end");
    ::std::assert_eq!(::std::fs::read(&ab).unwrap(), b"xyzB", "entry 1: bytes at the end");
    ''',
    'a_persistent_failure_closes_every_other_writer_before_giving_up': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab, ac, ad) = (part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac"), part(dir.path(), "ad"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::create_dir(&ab).unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![
        entry(&aa, Some(open_writer(&aa, b"kept a")), true),
        entry(&ab, None, true),
        entry(&ac, Some(open_writer(&ac, b"kept c")), true),
        entry(&ad, None, true),
    ];
    let descriptors = open_descriptors().len();
    let entries = listing(dir.path());
    let exit_code = ::uucore::error::get_exit_code();
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "entry 1 is a directory"), quoted_error(&ab, "Is a directory"), "error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (false, true), (false, false), (false, true)], "writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "standard error");
    ::std::assert_eq!(open_descriptors().len(), descriptors - 2, "open descriptors");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code");
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"kept a", "entry 0: bytes");
    ::std::assert_eq!(::std::fs::read(&ac).unwrap(), b"kept c", "entry 2: bytes");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&ab), Vec::<OsString>::new(), "entry 1 directory entries");
    ''',
    'a_failure_with_no_other_writer_open_is_reported_at_once': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let missing = dir.path().join("missing").join("part-aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&missing, None, true)];
    let capture = StderrCapture::start(&logs.path().join("stderr-1"));
    let result = call(&mut files, 0, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "lone entry in a missing directory"), quoted_error(&missing, "No such file or directory"),
        "lone entry: error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true)], "lone entry: writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "lone entry: standard error");
    let (aa, ac) = (part(dir.path(), "aa"), part(dir.path(), "ac"));
    let mut files = ::std::vec![entry(&aa, None, true), entry(&missing, None, true), entry(&ac, None, false)];
    let capture = StderrCapture::start(&logs.path().join("stderr-2"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "entries without writers"), quoted_error(&missing, "No such file or directory"),
        "entries without writers: error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true), (false, true), (false, false)], "entries without writers: writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "entries without writers: standard error");
    ::std::assert!(::std::fs::symlink_metadata(&aa).is_err(), "part-aa not created");
    ::std::assert!(::std::fs::symlink_metadata(&ac).is_err(), "part-ac not created");
    ''',
    'descriptor_exhaustion_closes_only_the_first_other_writer_and_retries': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let paths = [part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac"), part(dir.path(), "ad")];
    let mut files: OutFiles = paths.iter().map(|path| entry(path, None, true)).collect();
    let first = call(&mut files, 0, &settings);
    instantiated(first, "entry 0");
    instantiated(call(&mut files, 1, &settings), "entry 1");
    instantiated(call(&mut files, 2, &settings), "entry 2");
    write_to(&mut files, 0, b"chunk a");
    write_to(&mut files, 1, b"chunk b");
    write_to(&mut files, 2, b"chunk c");
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = {
        let _limit = DescriptorLimit::exhaust();
        call(&mut files, 3, &settings)
    };
    let printed = capture.finish();
    let pointer = instantiated(result, "entry 3 with no descriptor left");
    ::std::assert_eq!(stored(&files, 3), Some(pointer), "returned writer is entry 3's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (true, true), (true, true), (true, true)], "writers and is_new");
    ::std::assert_eq!(printed, "", "standard error");
    ::std::assert_eq!(::std::fs::read(&paths[0]).unwrap(), b"chunk a", "entry 0: bytes after closing");
    ::std::assert_eq!(::std::fs::metadata(&paths[3]).unwrap().len(), 0, "entry 3: length");
    let pointer = instantiated(call(&mut files, 0, &settings), "entry 0 reopened");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(status_flags(stored_file(&files, 0, "entry 0")), libc::O_WRONLY | libc::O_APPEND,
        "entry 0 reopened: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(states(&files), ::std::vec![(true, false), (true, true), (true, true), (true, true)], "writers and is_new after reopening");
    write_to(&mut files, 0, b" more");
    write_to(&mut files, 3, b"chunk d");
    ::std::mem::drop(files);
    for (path, bytes) in paths.iter().zip([&b"chunk a more"[..], &b"chunk b"[..], &b"chunk c"[..], &b"chunk d"[..]]) {
        ::std::assert_eq!(::std::fs::read(path).unwrap(), bytes, "{}: bytes", path.display());
    }
    ''',
    'descriptor_exhaustion_never_closes_the_requested_entry': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let paths = [part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac")];
    let mut files: OutFiles = paths.iter().map(|path| entry(path, None, true)).collect();
    let first = call(&mut files, 0, &settings);
    instantiated(first, "entry 0");
    instantiated(call(&mut files, 1, &settings), "entry 1");
    instantiated(call(&mut files, 2, &settings), "entry 2");
    write_to(&mut files, 0, b"zero");
    write_to(&mut files, 1, b"one");
    write_to(&mut files, 2, b"two");
    files[0].is_new = false;
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = {
        let _limit = DescriptorLimit::exhaust();
        call(&mut files, 0, &settings)
    };
    let printed = capture.finish();
    let pointer = instantiated(result, "entry 0, not new, open writer, no descriptor left");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, false), (false, false), (true, true)], "writers and is_new");
    ::std::assert_eq!(printed, "", "standard error");
    ::std::assert_eq!(status_flags(stored_file(&files, 0, "entry 0")), libc::O_WRONLY | libc::O_APPEND,
        "entry 0: F_GETFL without O_LARGEFILE");
    write_to(&mut files, 0, b"+");
    write_to(&mut files, 2, b"+");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&paths[0]).unwrap(), b"zero+", "entry 0: bytes");
    ::std::assert_eq!(::std::fs::read(&paths[1]).unwrap(), b"one", "entry 1: bytes");
    ::std::assert_eq!(::std::fs::read(&paths[2]).unwrap(), b"two+", "entry 2: bytes");
    ''',
    'filter_mode_failures_return_at_once_and_keep_the_other_writers': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let settings = settings_for(&input, Some("cat > \"$FILE\""));
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"kept")), true), entry(&input, None, true)];
    let capture = StderrCapture::start(&logs.path().join("stderr-1"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "filter, entry 1 is the input"), OVERWRITE, "entry 1 is the input: error text");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true)], "entry 1 is the input: writers and is_new");
    ::std::assert_eq!(printed, "", "entry 1 is the input: standard error");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"kept")), true), entry(&ab, None, true)];
    let capture = StderrCapture::start(&logs.path().join("stderr-2"));
    let result = {
        let _missing_shell = EnvGuard::set("SHELL", "/nonexistent/rlcrafter-shell");
        call(&mut files, 1, &settings)
    };
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "filter, shell that cannot start"), "No such file or directory",
        "shell that cannot start: error text");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true)], "shell that cannot start: writers and is_new");
    ::std::assert_eq!(printed, "", "shell that cannot start: standard error");
    ::std::assert!(::std::fs::symlink_metadata(&ab).is_err(), "part-ab not created");
    write_to(&mut files, 0, b" still open");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"kept still open", "entry 0: bytes");
    ''',
    'filter_mode_stores_a_writer_to_the_command': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let settings = settings_for(&input, Some("cat > \"$FILE\""));
    let mut files = ::std::vec![entry(&aa, None, true), entry(&ab, None, false)];
    let result = call(&mut files, 1, &settings);
    let file_variable = ::std::env::var_os("FILE");
    let pointer = instantiated(result, "filter, entry 1, not new");
    ::std::assert_eq!(stored(&files, 1), Some(pointer), "returned writer is entry 1's writer");
    ::std::assert_eq!(file_variable, Some(OsString::from("previous FILE value")), "FILE after the call");
    ::std::assert!(::std::matches!(files[1].maybe_writer, Some(Writer::Filter(_))), "entry 1 holds a filter writer");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true), (true, false)], "writers and is_new");
    write_to(&mut files, 1, b"piped bytes");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&ab).unwrap(), b"piped bytes", "part-ab bytes");
    ::std::assert!(::std::fs::symlink_metadata(&aa).is_err(), "part-aa not created");
    ''',
    'a_closed_entry_whose_file_is_gone_fails_to_reopen': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"kept a")), true), entry(&ab, None, false)];
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "entry 1 not new, file missing"), REOPEN, "error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (false, false)], "writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "standard error");
    ::std::assert!(::std::fs::symlink_metadata(&ab).is_err(), "part-ab not created");
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"kept a", "entry 0: bytes");
    ''',
    'an_entry_naming_the_input_is_refused_after_closing_the_other_writers': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let link = dir.path().join("input-link");
    let (aa, ac) = (part(dir.path(), "aa"), part(dir.path(), "ac"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::os::unix::fs::symlink("input", &link).unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![
        entry(&aa, Some(open_writer(&aa, b"kept a")), true),
        entry(&link, None, true),
        entry(&ac, Some(open_writer(&ac, b"kept c")), false),
    ];
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "entry 1 is a link to the input"), OVERWRITE, "error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (false, true), (false, false)], "writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "standard error");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    ::std::assert_eq!(::std::fs::read(&ac).unwrap(), b"kept c", "entry 2: bytes");
    ''',
    'localized_messages_count_the_writers_closed_before_giving_up': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab, ac, ad) = (part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac"), part(dir.path(), "ad"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::create_dir(&ac).unwrap();
    let _lang = EnvGuard::set("LANG", "en-US.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![
        entry(&aa, Some(open_writer(&aa, b"a")), true),
        entry(&ab, Some(open_writer(&ab, b"b")), false),
        entry(&ac, None, true),
        entry(&ad, Some(open_writer(&ad, b"d")), true),
    ];
    let capture = StderrCapture::start(&logs.path().join("stderr-1"));
    let result = call(&mut files, 2, &settings);
    let printed = capture.finish();
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    ::std::assert_eq!(refused(result, "localized, entry 2 is a directory"), quoted_error(&ac, "Is a directory"),
        "entry 2 is a directory: error text");
    ::std::assert_eq!(printed,
        error_line("at file descriptor limit, but no file descriptor left to close. Closed 3 writers before."),
        "entry 2 is a directory: standard error");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (false, false), (false, true), (false, false)],
        "entry 2 is a directory: writers and is_new");
    let missing = part(dir.path(), "ae");
    let mut lone = ::std::vec![entry(&missing, None, false)];
    let capture = StderrCapture::start(&logs.path().join("stderr-2"));
    let result = call(&mut lone, 0, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "localized, lone entry not new, file missing"),
        ::std::format!("unable to re-open {}; aborting", missing.as_os_str().quote()), "lone entry: error text");
    ::std::assert_eq!(printed,
        error_line("at file descriptor limit, but no file descriptor left to close. Closed 0 writers before."),
        "lone entry: standard error");
    ''',
}
