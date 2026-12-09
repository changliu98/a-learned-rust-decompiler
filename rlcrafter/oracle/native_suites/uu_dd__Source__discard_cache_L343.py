"""Supplemental cases for uu_dd::Source::discard_cache."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 11492
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::OpenOptionsExt;
use ::std::path::{Path, PathBuf};

const I64_MAX: u64 = i64::MAX as u64;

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

fn status_flags(file: &File) -> i32 {
    let flags = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    flags
}

fn set_nonblocking(file: &File) {
    let flags = status_flags(file);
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

fn handle(source: &Source) -> &File {
    match source {
        Source::File(file) | Source::StdinFile(file) | Source::Fifo(file) => file,
    }
}

fn into_file(source: Source) -> File {
    match source {
        Source::File(file) | Source::StdinFile(file) | Source::Fifo(file) => file,
    }
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn expect_ok(result: ::std::io::Result<()>, label: &str) {
    if let Err(error) = result {
        ::std::panic!("{label}: returned Err({error:?})");
    }
}

fn expect_os_error(result: ::std::io::Result<()>, code: i32, text: &str, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok(())"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(code), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), ::std::io::Error::from_raw_os_error(code).kind(), "{label}: error kind");
    ::std::assert_eq!(error.to_string(), ::std::format!("{text} (os error {code})"), "{label}: error text");
    ::std::assert!(error.get_ref().is_none(), "{label}: error has a custom payload");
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
'''
CASES = {
    'file_source_accepts_in_range_advice_on_a_regular_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let source = Source::File(reader_at(&path, 3));
    expect_ok(source.discard_cache(0, 10), "offset 0, length 10");
    for (offset, len) in [(0, 0), (0, 1), (3, 5), (9, 1), (10, 0), (11, 4096), (4096, 0), (0, I64_MAX),
                          (I64_MAX, 0), (I64_MAX, I64_MAX), (1 << 62, 1 << 62)] {
        expect_ok(source.discard_cache(offset, len), &::std::format!("offset {offset}, length {len}"));
    }
    let mut file = into_file(source);
    ::std::assert_eq!(file.stream_position().unwrap(), 3, "offset after the calls");
    let mut rest = Vec::new();
    file.read_to_end(&mut rest).unwrap();
    ::std::assert_eq!(rest, b"3456789", "bytes after the offset");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123456789", "file bytes");
    ''',
    'file_source_reports_einval_for_lengths_above_i64_max': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let source = Source::File(reader_at(&path, 0));
    expect_os_error(source.discard_cache(0, u64::MAX), ::libc::EINVAL, "Invalid argument", "offset 0, length u64::MAX");
    for (offset, len) in [(0, 1 << 63), (5, (1 << 63) + 7), (I64_MAX, u64::MAX), (u64::MAX, u64::MAX)] {
        expect_os_error(source.discard_cache(offset, len), ::libc::EINVAL, "Invalid argument",
            &::std::format!("offset {offset}, length {len}"));
    }
    for (offset, len) in [(u64::MAX, 0), (u64::MAX, 1), (1 << 63, 0), (u64::MAX, I64_MAX)] {
        expect_ok(source.discard_cache(offset, len), &::std::format!("offset {offset}, length {len}"));
    }
    let memfd_source = Source::File(memfd(b"memfd bytes"));
    expect_os_error(memfd_source.discard_cache(0, u64::MAX), ::libc::EINVAL, "Invalid argument",
        "memfd, offset 0, length u64::MAX");
    expect_ok(memfd_source.discard_cache(u64::MAX, 1), "memfd, offset u64::MAX, length 1");
    expect_ok(memfd_source.discard_cache(0, 0), "memfd, offset 0, length 0");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123456789", "file bytes");
    ''',
    'stdin_file_source_reports_espipe_and_keeps_the_handle': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"standard input bytes");
    let source = Source::StdinFile(reader_at(&path, 4));
    expect_os_error(source.discard_cache(0, 20), ::libc::ESPIPE, "Illegal seek", "offset 0, length 20");
    for (offset, len) in [(0, 0), (4, 1), (0, u64::MAX), (u64::MAX, u64::MAX)] {
        expect_os_error(source.discard_cache(offset, len), ::libc::ESPIPE, "Illegal seek",
            &::std::format!("offset {offset}, length {len}"));
    }
    let mut file = into_file(source);
    ::std::assert_eq!(file.stream_position().unwrap(), 4, "offset after the calls");
    let mut rest = Vec::new();
    file.read_to_end(&mut rest).unwrap();
    ::std::assert_eq!(rest, b"dard input bytes", "bytes after the offset");
    ''',
    'fifo_source_reports_espipe_and_leaves_the_pipe_unread': r'''
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"queued pipe bytes").unwrap();
    let source = Source::Fifo(reader);
    expect_os_error(source.discard_cache(0, 0), ::libc::ESPIPE, "Illegal seek", "offset 0, length 0");
    for (offset, len) in [(0, 17), (3, 1), (0, u64::MAX), (u64::MAX, 0)] {
        expect_os_error(source.discard_cache(offset, len), ::libc::ESPIPE, "Illegal seek",
            &::std::format!("offset {offset}, length {len}"));
    }
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"queued pipe bytes", "pipe bytes after the calls");
    writer.write_all(b"more").unwrap();
    ::std::assert_eq!(drain(&mut reader), b"more", "pipe bytes written after the calls");
    ''',
    'fifo_and_stdin_file_sources_report_espipe_for_seekable_handles': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"seekable bytes");
    let fifo = Source::Fifo(reader_at(&path, 2));
    expect_os_error(fifo.discard_cache(0, 14), ::libc::ESPIPE, "Illegal seek", "Fifo source over a regular file");
    let stdin = Source::StdinFile(memfd(b"memfd bytes"));
    expect_os_error(stdin.discard_cache(0, 0), ::libc::ESPIPE, "Illegal seek", "StdinFile source over a memfd");
    let file = Source::File(into_file(fifo));
    expect_ok(file.discard_cache(0, 14), "the same regular-file handle as a File source");
    let memfd_file = Source::File(into_file(stdin));
    expect_ok(memfd_file.discard_cache(0, 0), "the same memfd as a File source");
    ::std::assert_eq!(into_file(file).stream_position().unwrap(), 2, "regular-file offset after the calls");
    ::std::assert_eq!(into_file(memfd_file).stream_position().unwrap(), 0, "memfd offset after the calls");
    ''',
    'file_source_over_a_pipe_reports_the_kernel_espipe': r'''
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    set_nonblocking(&writer);
    writer.write_all(b"pipe bytes").unwrap();
    let source = Source::File(reader);
    expect_os_error(source.discard_cache(0, 0), ::libc::ESPIPE, "Illegal seek", "read end, offset 0, length 0");
    expect_os_error(source.discard_cache(0, u64::MAX), ::libc::ESPIPE, "Illegal seek", "read end, length u64::MAX");
    expect_os_error(source.discard_cache(7, 3), ::libc::ESPIPE, "Illegal seek", "read end, offset 7, length 3");
    let mut reader = into_file(source);
    ::std::assert_eq!(drain(&mut reader), b"pipe bytes", "pipe bytes after the calls");
    let write_end = Source::File(writer);
    expect_os_error(write_end.discard_cache(0, 0), ::libc::ESPIPE, "Illegal seek", "write end, offset 0, length 0");
    let mut writer = into_file(write_end);
    writer.write_all(b"after").unwrap();
    ::std::assert_eq!(drain(&mut reader), b"after", "pipe bytes written after the calls");
    ''',
    'file_source_over_an_o_path_handle_reports_ebadf': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"path-only bytes");
    let path_only = OpenOptions::new().read(true).custom_flags(::libc::O_PATH).open(&path).unwrap();
    let source = Source::File(path_only);
    expect_os_error(source.discard_cache(0, 0), ::libc::EBADF, "Bad file descriptor", "offset 0, length 0");
    expect_os_error(source.discard_cache(0, u64::MAX), ::libc::EBADF, "Bad file descriptor", "length u64::MAX");
    expect_os_error(source.discard_cache(3, 4), ::libc::EBADF, "Bad file descriptor", "offset 3, length 4");
    let stdin = Source::StdinFile(into_file(source));
    expect_os_error(stdin.discard_cache(0, 0), ::libc::ESPIPE, "Illegal seek", "the same handle as a StdinFile source");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"path-only bytes", "file bytes");
    ''',
    'file_source_passes_other_descriptor_types_to_the_kernel': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "write-only", b"write-only bytes");
    let empty = write_file(dir.path(), "empty", b"");
    let write_only = Source::File(OpenOptions::new().write(true).open(&path).unwrap());
    expect_ok(write_only.discard_cache(0, 0), "write-only regular file");
    expect_os_error(write_only.discard_cache(0, u64::MAX), ::libc::EINVAL, "Invalid argument",
        "write-only regular file, length u64::MAX");
    let empty_source = Source::File(File::open(&empty).unwrap());
    expect_ok(empty_source.discard_cache(0, 0), "empty file");
    expect_ok(empty_source.discard_cache(100, 100), "empty file, offset 100, length 100");
    let null = Source::File(File::open("/dev/null").unwrap());
    expect_ok(null.discard_cache(0, 0), "/dev/null");
    expect_os_error(null.discard_cache(0, u64::MAX), ::libc::EINVAL, "Invalid argument", "/dev/null, length u64::MAX");
    let (left, _right) = ::std::os::unix::net::UnixStream::pair().unwrap();
    left.set_nonblocking(true).unwrap();
    let socket = Source::File(File::from(OwnedFd::from(left)));
    expect_ok(socket.discard_cache(0, 0), "UNIX-domain socket");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"write-only bytes", "write-only file bytes");
    ''',
    'calls_keep_offsets_flags_descriptors_stderr_and_exit_code': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let source = Source::File(reader_at(&path, 6));
    let (pipe_reader, _pipe_writer) = pipe();
    set_nonblocking(&pipe_reader);
    let fifo = Source::Fifo(pipe_reader);
    let stdin = Source::StdinFile(memfd(b"memfd bytes"));
    let flags = (status_flags(handle(&source)), status_flags(handle(&fifo)), status_flags(handle(&stdin)));
    let descriptors = open_fd_count();
    let exit_code = ::uucore::error::get_exit_code();
    let (results, stderr) = capture_stderr(dir.path(), || {
        [source.discard_cache(0, 10), source.discard_cache(0, u64::MAX), fifo.discard_cache(0, 0),
         stdin.discard_cache(5, 5)]
    });
    let [first, second, third, fourth] = results;
    expect_ok(first, "File source, offset 0, length 10");
    expect_os_error(second, ::libc::EINVAL, "Invalid argument", "File source, length u64::MAX");
    expect_os_error(third, ::libc::ESPIPE, "Illegal seek", "Fifo source");
    expect_os_error(fourth, ::libc::ESPIPE, "Illegal seek", "StdinFile source");
    ::std::assert_eq!(stderr, "", "standard error");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code");
    ::std::assert_eq!((status_flags(handle(&source)), status_flags(handle(&fifo)), status_flags(handle(&stdin))), flags,
        "status flags");
    ::std::assert_eq!(into_file(source).stream_position().unwrap(), 6, "File source offset");
    ::std::assert_eq!(into_file(stdin).stream_position().unwrap(), 0, "StdinFile source offset");
    ''',
}
