"""Supplemental cases for uu_dd::Source::skip."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 8484
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::OpenOptionsExt;
use ::std::path::{Path, PathBuf};

const I64_MAX: u64 = i64::MAX as u64;
/// Unlocalized message identifiers, which is what `translate!` yields before localization is set up.
const SKIP_OFFSET: &str = "dd-error-cannot-skip-offset";
const SKIP_INVALID: &str = "dd-error-cannot-skip-invalid";
const UNWRAP_PANIC: &str = "called `Result::unwrap()` on an `Err` value: TryFromIntError(PosOverflow)";

fn write_file(dir: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let path = dir.join(name);
    ::std::fs::write(&path, bytes).unwrap();
    path
}

/// A read-only handle on `path` at `offset`.
fn reader_at(path: &Path, offset: u64) -> File {
    let mut file = File::open(path).unwrap();
    file.seek(SeekFrom::Start(offset)).unwrap();
    file
}

fn path_only(path: &Path) -> File {
    OpenOptions::new().read(true).custom_flags(::libc::O_PATH).open(path).unwrap()
}

fn memfd(bytes: &[u8]) -> File {
    let fd = unsafe { ::libc::memfd_create(c"rlcrafter-dd".as_ptr(), ::libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    file.rewind().unwrap();
    file
}

fn pipe() -> (File, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    (File::from(OwnedFd::from(reader)), File::from(OwnedFd::from(writer)))
}

fn set_nonblocking(file: &File) {
    let flags = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    ::std::assert_eq!(unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0,
        "F_SETFL O_NONBLOCK");
}

/// Every byte the pipe holds now; the read end is made non-blocking first.
fn drain(reader: &mut File) -> Vec<u8> {
    set_nonblocking(reader);
    let mut bytes = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => break,
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => break,
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
    bytes
}

fn into_file(source: Source) -> File {
    match source {
        Source::File(file) | Source::StdinFile(file) | Source::Fifo(file) => file,
    }
}

struct StderrGuard(i32);

impl Drop for StderrGuard {
    fn drop(&mut self) {
        unsafe {
            ::libc::dup2(self.0, 2);
            ::libc::close(self.0);
        }
    }
}

/// Runs `call` with descriptor 2 on a file in `dir`; returns its value and the text written to descriptor 2.
fn capture_stderr<T>(dir: &Path, call: impl FnOnce() -> T) -> (T, String) {
    let path = dir.join("captured-stderr");
    let sink = File::create(&path).unwrap();
    let saved = unsafe { ::libc::dup(2) };
    ::std::assert!(saved >= 0, "dup(2)");
    let guard = StderrGuard(saved);
    ::std::assert_eq!(unsafe { ::libc::dup2(sink.as_raw_fd(), 2) }, 2, "dup2 onto descriptor 2");
    let value = call();
    ::std::mem::drop(guard);
    ::std::mem::drop(sink);
    let text = String::from_utf8_lossy(&::std::fs::read(&path).unwrap()).into_owned();
    ::std::fs::remove_file(&path).unwrap();
    (value, text)
}

/// Restores the uucore exit code when dropped.
struct ExitCodeGuard(i32);

impl Drop for ExitCodeGuard {
    fn drop(&mut self) {
        ::uucore::error::set_exit_code(self.0);
    }
}

/// Calls the target with descriptor 2 captured and the uucore exit code set to 0 beforehand.
/// Returns the result, the text written to descriptor 2 and the exit code after the call;
/// the exit code from before is restored.
fn skip_captured(dir: &Path, source: &mut Source, n: u64, ibs: usize) -> (::std::io::Result<u64>, String, i32) {
    let _restore = ExitCodeGuard(::uucore::error::get_exit_code());
    ::uucore::error::set_exit_code(0);
    let (result, stderr) = capture_stderr(dir, || source.skip(n, ibs));
    (result, stderr, ::uucore::error::get_exit_code())
}

/// The line `show_error!` writes for `message`.
fn diagnostic(message: &str) -> String {
    ::std::format!("{}: {message}\n", ::uucore::util_name())
}

/// `message` is the diagnostic expected on descriptor 2, if any.
fn expect_skip(dir: &Path, source: &mut Source, n: u64, ibs: usize, expected: u64, message: Option<&str>,
               exit_code: i32, label: &str) {
    let (result, stderr, code) = skip_captured(dir, source, n, ibs);
    match result {
        Ok(count) => ::std::assert_eq!(count, expected, "{label}: returned count"),
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
    ::std::assert_eq!(stderr, message.map(diagnostic).unwrap_or_default(), "{label}: standard error");
    ::std::assert_eq!(code, exit_code, "{label}: uucore exit code");
}

/// The target must fail like `expected`, with `text` as its message, printing nothing and keeping the exit code.
fn expect_skip_error(dir: &Path, source: &mut Source, n: u64, ibs: usize, expected: &::std::io::Error, text: &str,
                     label: &str) {
    let (result, stderr, code) = skip_captured(dir, source, n, ibs);
    let error = match result {
        Ok(count) => ::std::panic!("{label}: returned Ok({count})"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), expected.raw_os_error(), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), expected.kind(), "{label}: error kind");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
    ::std::assert!(error.get_ref().is_none(), "{label}: error has a custom payload");
    ::std::assert_eq!(stderr, "", "{label}: standard error");
    ::std::assert_eq!(code, 0, "{label}: uucore exit code");
}

fn os_error(code: i32) -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(code)
}

fn expect_unwrap_panic(caught: ::std::thread::Result<::std::io::Result<u64>>, label: &str) {
    let payload = match caught {
        Ok(result) => ::std::panic!("{label}: returned {result:?}"),
        Err(payload) => payload,
    };
    let text = match (payload.downcast_ref::<String>(), payload.downcast_ref::<&str>()) {
        (Some(text), _) => text.clone(),
        (None, Some(text)) => String::from(*text),
        (None, None) => String::from("<panic payload is not text>"),
    };
    ::std::assert_eq!(text, UNWRAP_PANIC, "{label}: panic message");
}
'''
CASES = {
    'file_source_seeks_forward_and_returns_the_new_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 2);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::File(handle);
    expect_skip(dir.path(), &mut source, 3, 512, 5, None, 0, "skip 3 at offset 2");
    let mut next = [0u8; 2];
    shared.read_exact(&mut next).unwrap();
    ::std::assert_eq!(&next, b"56", "bytes after the skip");
    expect_skip(dir.path(), &mut source, 0, 7, 7, None, 0, "skip 0 at offset 7");
    expect_skip(dir.path(), &mut source, 3, 0, 10, None, 0, "skip 3 with ibs 0 at offset 7");
    expect_skip(dir.path(), &mut source, 5, 1, 15, None, 0, "skip 5 at the end of a 10-byte file");
    expect_skip(dir.path(), &mut source, 1 << 30, 4, (1 << 30) + 15, None, 0, "skip 2^30 at offset 15");
    ::std::assert_eq!(shared.stream_position().unwrap(), (1 << 30) + 15, "offset after the skips");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123456789", "file bytes");
    ''',
    'file_source_on_a_memfd_reaches_i64_max_and_reports_overflow': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let handle = memfd(b"memfd bytes");
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::File(handle);
    expect_skip(dir.path(), &mut source, I64_MAX, 1, I64_MAX, None, 0, "skip i64::MAX at offset 0");
    shared.seek(SeekFrom::Start(1)).unwrap();
    expect_skip(dir.path(), &mut source, I64_MAX - 1, 1, I64_MAX, None, 0, "skip i64::MAX - 1 at offset 1");
    shared.seek(SeekFrom::Start(1)).unwrap();
    expect_skip_error(dir.path(), &mut source, I64_MAX, 1, &os_error(::libc::EINVAL), "Invalid argument (os error 22)",
        "skip i64::MAX at offset 1");
    ::std::assert_eq!(shared.stream_position().unwrap(), 1, "offset after the failed skip");
    ::std::assert_eq!(shared.metadata().unwrap().len(), 11, "memfd length");
    ''',
    'file_source_panics_for_counts_above_i64_max': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 1);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::File(handle);
    expect_skip(dir.path(), &mut source, 1, 1, 2, None, 0, "skip 1 at offset 1");
    let caught = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| source.skip(1 << 63, 512)));
    expect_unwrap_panic(caught, "skip 2^63 of a regular file");
    let caught = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| source.skip(u64::MAX, 1)));
    expect_unwrap_panic(caught, "skip u64::MAX of a regular file");
    ::std::assert_eq!(shared.stream_position().unwrap(), 2, "offset after the panics");
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"pipe bytes").unwrap();
    let mut pipe_source = Source::File(reader);
    let caught = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| pipe_source.skip(u64::MAX, 4)));
    expect_unwrap_panic(caught, "skip u64::MAX of a pipe");
    let mut reader = into_file(pipe_source);
    ::std::assert_eq!(drain(&mut reader), b"pipe bytes", "pipe bytes after the panic");
    ''',
    'file_source_reports_seek_errors_without_reading': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"abcdef").unwrap();
    let mut source = Source::File(reader);
    expect_skip_error(dir.path(), &mut source, 3, 2, &os_error(::libc::ESPIPE), "Illegal seek (os error 29)",
        "skip 3 of a pipe");
    expect_skip_error(dir.path(), &mut source, 0, 2, &os_error(::libc::ESPIPE), "Illegal seek (os error 29)",
        "skip 0 of a pipe");
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"abcdef", "pipe bytes after the skips");
    let path = write_file(dir.path(), "input", b"path-only bytes");
    let mut handle_only = Source::File(path_only(&path));
    expect_skip_error(dir.path(), &mut handle_only, 4, 2, &os_error(::libc::EBADF), "Bad file descriptor (os error 9)",
        "skip 4 of an O_PATH handle");
    ''',
    'fifo_source_reads_and_discards_exactly_the_count': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"abcdefghij").unwrap();
    let mut source = Source::Fifo(reader);
    expect_skip(dir.path(), &mut source, 4, 3, 4, None, 0, "skip 4 of 10 queued bytes with ibs 3");
    expect_skip(dir.path(), &mut source, 0, 3, 0, None, 0, "skip 0 with ibs 3");
    expect_skip(dir.path(), &mut source, 2, 4096, 2, None, 0, "skip 2 with ibs 4096");
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"ghij", "pipe bytes after the skips");
    writer.write_all(b"klmnop").unwrap();
    let mut refilled = Source::Fifo(reader);
    expect_skip(dir.path(), &mut refilled, 6, 4, 6, None, 0, "skip all 6 queued bytes with ibs 4");
    let pattern: Vec<u8> = (0..70_000u32).map(|index| (index % 251) as u8).collect();
    let handle = memfd(&pattern);
    let mut shared = handle.try_clone().unwrap();
    let mut memfd_source = Source::Fifo(handle);
    expect_skip(dir.path(), &mut memfd_source, 65_537, 4096, 65_537, None, 0, "skip 65537 of a memfd with ibs 4096");
    ::std::assert_eq!(shared.stream_position().unwrap(), 65_537, "memfd offset");
    let mut next = [0u8; 3];
    shared.read_exact(&mut next).unwrap();
    ::std::assert_eq!(next[..], pattern[65_537..65_540], "memfd bytes after the skip");
    ''',
    'fifo_source_stops_at_end_of_input_without_a_diagnostic': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, mut writer) = pipe();
    writer.write_all(b"abc").unwrap();
    ::std::mem::drop(writer);
    let mut source = Source::Fifo(reader);
    expect_skip(dir.path(), &mut source, 10, 4, 3, None, 0, "skip 10 of 3 bytes before end of input");
    expect_skip(dir.path(), &mut source, 5, 4, 0, None, 0, "skip 5 at end of input");
    expect_skip(dir.path(), &mut source, u64::MAX, 4, 0, None, 0, "skip u64::MAX at end of input");
    let path = write_file(dir.path(), "input", b"abc");
    let handle = reader_at(&path, 1);
    let mut shared = handle.try_clone().unwrap();
    let mut file_source = Source::Fifo(handle);
    expect_skip(dir.path(), &mut file_source, 10, 2, 2, None, 0, "skip 10 at offset 1 of a 3-byte file");
    ::std::assert_eq!(shared.stream_position().unwrap(), 3, "file offset");
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"xyz").unwrap();
    let mut zero_ibs = Source::Fifo(reader);
    expect_skip(dir.path(), &mut zero_ibs, 2, 0, 0, None, 0, "skip 2 with ibs 0");
    let mut reader = into_file(zero_ibs);
    ::std::assert_eq!(drain(&mut reader), b"xyz", "pipe bytes after the skip with ibs 0");
    ''',
    'fifo_source_reports_read_and_allocation_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    let mut source = Source::Fifo(reader);
    expect_skip_error(dir.path(), &mut source, 1, 1, &os_error(::libc::EAGAIN),
        "Resource temporarily unavailable (os error 11)", "skip 1 of an empty non-blocking pipe");
    writer.write_all(b"abc").unwrap();
    expect_skip_error(dir.path(), &mut source, 5, 8, &os_error(::libc::EAGAIN),
        "Resource temporarily unavailable (os error 11)", "skip 5 of 3 queued bytes");
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"", "pipe bytes after the failed skip");
    writer.write_all(b"def").unwrap();
    let mut refilled = Source::Fifo(reader);
    expect_skip_error(dir.path(), &mut refilled, u64::MAX, usize::MAX, &::std::io::Error::from(ErrorKind::OutOfMemory),
        "out of memory", "skip u64::MAX with ibs usize::MAX");
    let mut reader = into_file(refilled);
    ::std::assert_eq!(drain(&mut reader), b"def", "pipe bytes after the allocation failure");
    let path = write_file(dir.path(), "input", b"bytes");
    let mut write_only = Source::Fifo(OpenOptions::new().write(true).open(&path).unwrap());
    expect_skip_error(dir.path(), &mut write_only, 3, 2, &os_error(::libc::EBADF), "Bad file descriptor (os error 9)",
        "skip 3 of a write-only handle");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"bytes", "file bytes");
    ''',
    'stdin_file_source_seeks_and_returns_the_requested_count': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 2);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut source, 3, 512, 3, None, 0, "skip 3 at offset 2");
    ::std::assert_eq!(shared.stream_position().unwrap(), 5, "offset after skip 3");
    expect_skip(dir.path(), &mut source, 5, 1, 5, None, 0, "skip 5 to exactly the end");
    expect_skip(dir.path(), &mut source, 0, 0, 0, None, 0, "skip 0 at the end");
    ::std::assert_eq!(shared.stream_position().unwrap(), 10, "offset at the end");
    let handle = memfd(b"memfd");
    let mut memfd_shared = handle.try_clone().unwrap();
    let mut memfd_source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut memfd_source, 4, 0, 4, None, 0, "skip 4 of a 5-byte memfd with ibs 0");
    ::std::assert_eq!(memfd_shared.stream_position().unwrap(), 4, "memfd offset");
    ''',
    'stdin_file_source_warns_when_the_offset_passes_the_end': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 0);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut source, 11, 4, 11, Some(SKIP_OFFSET), 0, "skip 11 of a 10-byte file");
    ::std::assert_eq!(shared.stream_position().unwrap(), 11, "offset after the skip");
    expect_skip(dir.path(), &mut source, 0, 4, 0, Some(SKIP_OFFSET), 0, "skip 0 at offset 11 of 10");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123456789", "file bytes");
    let handle = memfd(b"memfd");
    let mut memfd_shared = handle.try_clone().unwrap();
    let mut memfd_source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut memfd_source, I64_MAX, 4, I64_MAX, Some(SKIP_OFFSET), 0, "skip i64::MAX of a memfd");
    ::std::assert_eq!(memfd_shared.stream_position().unwrap(), I64_MAX, "memfd offset");
    let mut null = Source::StdinFile(File::open("/dev/null").unwrap());
    expect_skip(dir.path(), &mut null, 5, 1, 5, None, 0, "skip 5 of /dev/null");
    expect_skip(dir.path(), &mut null, I64_MAX, 1, I64_MAX, None, 0, "skip i64::MAX of /dev/null");
    ''',
    'stdin_file_source_reads_and_discards_from_a_pipe': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"abcdefghij").unwrap();
    let mut source = Source::StdinFile(reader);
    expect_skip(dir.path(), &mut source, 4, 3, 4, None, 0, "skip 4 of 10 queued bytes with ibs 3");
    expect_skip(dir.path(), &mut source, 2, 0, 0, Some(SKIP_OFFSET), 0, "skip 2 with ibs 0");
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"efghij", "pipe bytes after the skips");
    writer.write_all(b"abc").unwrap();
    ::std::mem::drop(writer);
    let mut closed = Source::StdinFile(reader);
    expect_skip(dir.path(), &mut closed, 10, 4, 3, Some(SKIP_OFFSET), 0, "skip 10 of 3 bytes before end of input");
    expect_skip(dir.path(), &mut closed, I64_MAX, 4, 0, Some(SKIP_OFFSET), 0, "skip i64::MAX at end of input");
    ''',
    'stdin_file_source_rejects_unusable_counts_with_exit_code_1': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 3);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut source, 1 << 63, 4, 0, Some(SKIP_INVALID), 1, "skip 2^63 of a regular file");
    expect_skip(dir.path(), &mut source, u64::MAX, 4, 0, Some(SKIP_INVALID), 1, "skip u64::MAX of a regular file");
    ::std::assert_eq!(shared.stream_position().unwrap(), 3, "offset after the refusals");
    let handle = memfd(b"memfd");
    let mut memfd_shared = handle.try_clone().unwrap();
    memfd_shared.seek(SeekFrom::Start(1)).unwrap();
    let mut memfd_source = Source::StdinFile(handle);
    expect_skip(dir.path(), &mut memfd_source, I64_MAX, 4, 0, Some(SKIP_INVALID), 1, "skip i64::MAX at offset 1 of a memfd");
    ::std::assert_eq!(memfd_shared.stream_position().unwrap(), 1, "memfd offset");
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"pipe bytes").unwrap();
    let mut pipe_source = Source::StdinFile(reader);
    expect_skip(dir.path(), &mut pipe_source, u64::MAX, 4, 0, Some(SKIP_INVALID), 1, "skip u64::MAX of a pipe");
    let mut reader = into_file(pipe_source);
    ::std::assert_eq!(drain(&mut reader), b"pipe bytes", "pipe bytes after the refusal");
    let mut handle_only = Source::StdinFile(path_only(&path));
    expect_skip(dir.path(), &mut handle_only, 4, 2, 0, Some(SKIP_INVALID), 1, "skip 4 of an O_PATH handle");
    ''',
    'stdin_file_source_propagates_pipe_read_errors': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (reader, writer) = pipe();
    set_nonblocking(&reader);
    set_nonblocking(&writer);
    let mut source = Source::StdinFile(reader);
    expect_skip_error(dir.path(), &mut source, 3, 2, &os_error(::libc::EAGAIN),
        "Resource temporarily unavailable (os error 11)", "skip 3 of an empty non-blocking pipe");
    let mut write_end = Source::StdinFile(writer);
    expect_skip_error(dir.path(), &mut write_end, 3, 2, &os_error(::libc::EBADF), "Bad file descriptor (os error 9)",
        "skip 3 of a pipe write end");
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"ab").unwrap();
    let mut partial = Source::StdinFile(reader);
    expect_skip_error(dir.path(), &mut partial, 4, 8, &os_error(::libc::EAGAIN),
        "Resource temporarily unavailable (os error 11)", "skip 4 of 2 queued bytes");
    let mut reader = into_file(partial);
    ::std::assert_eq!(drain(&mut reader), b"", "pipe bytes after the failed skip");
    ''',
    'stdin_file_diagnostics_name_standard_input_when_localized': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"four");
    let mut source = Source::StdinFile(reader_at(&path, 0));
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let past_end = ::uucore::translate!("dd-error-cannot-skip-offset", "file" => "standard input");
    let invalid = ::uucore::translate!("dd-error-cannot-skip-invalid", "file" => "standard input");
    expect_skip(dir.path(), &mut source, 10, 1, 10, Some(past_end.as_str()), 0, "skip 10 of a 4-byte file");
    expect_skip(dir.path(), &mut source, u64::MAX, 1, 0, Some(invalid.as_str()), 1, "skip u64::MAX");
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    ::std::assert!(past_end != SKIP_OFFSET && past_end.contains("standard input"), "localized text {past_end:?}");
    ::std::assert!(invalid != SKIP_INVALID && invalid.contains("standard input"), "localized text {invalid:?}");
    ''',
}
