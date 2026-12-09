"""Supplemental cases for uu_split::OutFiles::get_writer."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 38608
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
    files.get_writer(index, settings).map(|writer| writer as *const Writer)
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
    'an_open_writer_is_returned_as_is': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"abc")), true), entry(&ab, None, true)];
    let descriptor = stored_file(&files, 0, "entry 0").as_raw_fd();
    let before = stored(&files, 0);
    let descriptors = open_descriptors().len();
    let result = call(&mut files, 0, &settings);
    let pointer = instantiated(result, "entry 0 with an open writer");
    ::std::assert_eq!(Some(pointer), before, "returned writer is entry 0's writer");
    ::std::assert_eq!(stored(&files, 0), before, "entry 0's writer");
    ::std::assert_eq!(open_descriptors().len(), descriptors, "open descriptors");
    let mut handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(handle.as_raw_fd(), descriptor, "entry 0's descriptor");
    ::std::assert_eq!(handle.stream_position().unwrap(), 3, "entry 0's offset");
    ::std::assert_eq!(status_flags(handle), libc::O_WRONLY, "entry 0: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"abc", "entry 0: bytes");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true)], "writers and is_new");
    ::std::assert!(::std::fs::symlink_metadata(&ab).is_err(), "part-ab not created");
    write_to(&mut files, 0, b"def");
    let again = instantiated(call(&mut files, 0, &settings), "entry 0 again");
    ::std::assert_eq!(Some(again), before, "returned writer the second time");
    ::std::assert_eq!(stored_file(&files, 0, "entry 0").as_raw_fd(), descriptor, "entry 0's descriptor the second time");
    write_to(&mut files, 0, b"ghi");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"abcdefghi", "entry 0: bytes at the end");
    ''',
    'an_open_writer_is_returned_even_when_its_name_can_no_longer_be_opened': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"abc")), true)];
    ::std::fs::remove_file(&aa).unwrap();
    ::std::fs::create_dir(&aa).unwrap();
    let descriptor = stored_file(&files, 0, "entry 0").as_raw_fd();
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 0, &settings);
    let printed = capture.finish();
    let pointer = instantiated(result, "entry 0 whose name is now a directory");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    let handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(handle.as_raw_fd(), descriptor, "entry 0's descriptor");
    ::std::assert_eq!(handle.metadata().unwrap().nlink(), 0, "entry 0's file links");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true)], "writers and is_new");
    ::std::assert_eq!(printed, "", "standard error");
    ::std::assert!(::std::fs::metadata(&aa).unwrap().is_dir(), "directory kept");
    ::std::assert_eq!(listing(&aa), Vec::<OsString>::new(), "directory entries");
    let mut own = ::std::vec![entry(&ab, Some(open_writer(&ab, b"xyz")), true)];
    let as_input = settings_for(&ab, None);
    let pointer = instantiated(call(&mut own, 0, &as_input), "entry 0 names the input");
    ::std::assert_eq!(stored(&own, 0), Some(pointer), "returned writer is the input-named entry's writer");
    ::std::assert_eq!(::std::fs::read(&ab).unwrap(), b"xyz", "input-named entry: bytes");
    write_to(&mut own, 0, b"!");
    ::std::mem::drop(own);
    ::std::assert_eq!(::std::fs::read(&ab).unwrap(), b"xyz!", "input-named entry: bytes at the end");
    ''',
    'an_open_writer_is_returned_in_filter_mode_without_running_the_command': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let aa = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let settings = settings_for(&input, Some("echo ran > \"$FILE.ran\"; cat > /dev/null"));
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"abc")), true)];
    let entries = listing(dir.path());
    let pointer = instantiated(call(&mut files, 0, &settings), "filter, entry 0 with an open file writer");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert!(::std::matches!(files[0].maybe_writer, Some(Writer::File(_))), "entry 0 holds a file writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true)], "writers and is_new");
    write_to(&mut files, 0, b"def");
    ::std::mem::drop(files);
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"abcdef", "entry 0: bytes");
    ''',
    'a_missing_writer_of_a_new_entry_creates_or_truncates_its_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab) = (part(dir.path(), "aa"), part(dir.path(), "ab"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&ab, b"stale bytes").unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![entry(&aa, None, true), entry(&ab, None, true)];
    let before = listing(dir.path());
    let result = {
        let _umask = UmaskGuard::set(0o022);
        call(&mut files, 0, &settings)
    };
    let pointer = instantiated(result, "entry 0, new, no file");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true)], "writers and is_new");
    ::std::assert_eq!(listing(dir.path()), with_entry(before, "part-aa"), "directory entries");
    let metadata = ::std::fs::metadata(&aa).unwrap();
    ::std::assert_eq!(metadata.len(), 0, "entry 0: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "entry 0: mode");
    ::std::assert_eq!(file_identity(stored_file(&files, 0, "entry 0")), identity(&aa), "entry 0: handle identity");
    ::std::assert_eq!(status_flags(stored_file(&files, 0, "entry 0")), libc::O_WRONLY, "entry 0: F_GETFL without O_LARGEFILE");
    let existing = identity(&ab);
    let pointer = instantiated(call(&mut files, 1, &settings), "entry 1, new, existing file");
    ::std::assert_eq!(stored(&files, 1), Some(pointer), "returned writer is entry 1's writer");
    ::std::assert_eq!(identity(&ab), existing, "entry 1: file identity");
    ::std::assert_eq!(::std::fs::metadata(&ab).unwrap().len(), 0, "entry 1: length");
    ::std::assert_eq!(file_identity(stored_file(&files, 1, "entry 1")), existing, "entry 1: handle identity");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (true, true)], "writers and is_new after entry 1");
    ''',
    'a_missing_writer_of_a_closed_entry_is_reopened_for_appending': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let aa = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&aa, b"first ").unwrap();
    let settings = settings_for(&input, None);
    let before = identity(&aa);
    let mut files = ::std::vec![entry(&aa, None, false)];
    let pointer = instantiated(call(&mut files, 0, &settings), "entry 0, not new");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, false)], "writers and is_new");
    ::std::assert_eq!(::std::fs::metadata(&aa).unwrap().len(), 6, "length");
    let handle = stored_file(&files, 0, "entry 0");
    ::std::assert_eq!(file_identity(handle), before, "handle identity");
    ::std::assert_eq!(status_flags(handle), libc::O_WRONLY | libc::O_APPEND, "F_GETFL without O_LARGEFILE");
    write_to(&mut files, 0, b"second");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"first second", "bytes");
    ''',
    'writers_are_created_only_for_requested_entries_and_kept_between_calls': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let paths = [part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac")];
    let mut files: OutFiles = paths.iter().map(|path| entry(path, None, true)).collect();
    let first = call(&mut files, 2, &settings);
    let third = instantiated(first, "entry 2");
    write_to(&mut files, 2, b"c");
    instantiated(call(&mut files, 0, &settings), "entry 0");
    write_to(&mut files, 0, b"a");
    let again = instantiated(call(&mut files, 2, &settings), "entry 2 again");
    ::std::assert_eq!(again, third, "entry 2's writer the second time");
    ::std::assert_eq!(::std::fs::read(&paths[2]).unwrap(), b"c", "entry 2: bytes after the second call");
    write_to(&mut files, 2, b"C");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true), (true, true)], "writers and is_new");
    ::std::assert!(::std::fs::symlink_metadata(&paths[1]).is_err(), "part-ab not created");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&paths[0]).unwrap(), b"a", "entry 0: bytes");
    ::std::assert_eq!(::std::fs::read(&paths[2]).unwrap(), b"cC", "entry 2: bytes");
    ''',
    'a_missing_writer_that_cannot_be_opened_closes_the_other_writers_and_fails': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let (aa, ab, ac) = (part(dir.path(), "aa"), part(dir.path(), "ab"), part(dir.path(), "ac"));
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::create_dir(&ab).unwrap();
    let settings = settings_for(&input, None);
    let mut files = ::std::vec![
        entry(&aa, Some(open_writer(&aa, b"kept a")), true),
        entry(&ab, None, true),
        entry(&ac, Some(open_writer(&ac, b"kept c")), false),
    ];
    let descriptors = open_descriptors().len();
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "entry 1 is a directory"), quoted_error(&ab, "Is a directory"), "error text");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (false, true), (false, false)], "writers and is_new");
    ::std::assert_eq!(printed, error_line(LIMIT), "standard error");
    ::std::assert_eq!(open_descriptors().len(), descriptors - 2, "open descriptors");
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"kept a", "entry 0: bytes");
    ::std::assert_eq!(::std::fs::read(&ac).unwrap(), b"kept c", "entry 2: bytes");
    ::std::assert_eq!(listing(&ab), Vec::<OsString>::new(), "entry 1 directory entries");
    ''',
    'descriptor_exhaustion_closes_one_other_writer_and_open_writers_need_no_descriptor': r'''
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
    let (missing, open) = {
        let _limit = DescriptorLimit::exhaust();
        let missing = call(&mut files, 3, &settings);
        let open = call(&mut files, 1, &settings);
        (missing, open)
    };
    let printed = capture.finish();
    let fourth = instantiated(missing, "entry 3 with no descriptor left");
    let second = instantiated(open, "entry 1, open, with no descriptor left");
    ::std::assert_eq!(stored(&files, 3), Some(fourth), "returned writer is entry 3's writer");
    ::std::assert_eq!(stored(&files, 1), Some(second), "returned writer is entry 1's writer");
    ::std::assert_eq!(states(&files), ::std::vec![(false, false), (true, true), (true, true), (true, true)], "writers and is_new");
    ::std::assert_eq!(printed, "", "standard error");
    write_to(&mut files, 1, b"+");
    write_to(&mut files, 3, b"chunk d");
    ::std::mem::drop(files);
    for (path, bytes) in paths.iter().zip([&b"chunk a"[..], &b"chunk b+"[..], &b"chunk c"[..], &b"chunk d"[..]]) {
        ::std::assert_eq!(::std::fs::read(path).unwrap(), bytes, "{}: bytes", path.display());
    }
    ''',
    'a_missing_writer_in_filter_mode_starts_the_command_once': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let aa = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let settings = settings_for(&input, Some("cat > \"$FILE\""));
    let mut files = ::std::vec![entry(&aa, None, true)];
    let result = call(&mut files, 0, &settings);
    let file_variable = ::std::env::var_os("FILE");
    let pointer = instantiated(result, "filter, entry 0 without a writer");
    ::std::assert_eq!(stored(&files, 0), Some(pointer), "returned writer is entry 0's writer");
    ::std::assert_eq!(file_variable, Some(OsString::from("previous FILE value")), "FILE after the call");
    ::std::assert!(::std::matches!(files[0].maybe_writer, Some(Writer::Filter(_))), "entry 0 holds a filter writer");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true)], "writers and is_new");
    write_to(&mut files, 0, b"piped bytes");
    let again = instantiated(call(&mut files, 0, &settings), "filter, entry 0 again");
    ::std::assert_eq!(again, pointer, "entry 0's writer the second time");
    write_to(&mut files, 0, b" and more");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"piped bytes and more", "part-aa bytes");
    ''',
    'filter_mode_failures_for_a_missing_writer_keep_the_other_writers': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let logs = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let aa = part(dir.path(), "aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let settings = settings_for(&input, Some("cat > \"$FILE\""));
    let mut files = ::std::vec![entry(&aa, Some(open_writer(&aa, b"kept")), true), entry(&input, None, true)];
    let capture = StderrCapture::start(&logs.path().join("stderr"));
    let result = call(&mut files, 1, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(refused(result, "filter, entry 1 is the input"), OVERWRITE, "error text");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true)], "writers and is_new");
    ::std::assert_eq!(printed, "", "standard error");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    write_to(&mut files, 0, b" still open");
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(&aa).unwrap(), b"kept still open", "entry 0: bytes");
    ''',
    'a_missing_writer_whose_file_is_gone_fails_to_reopen': r'''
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
}
