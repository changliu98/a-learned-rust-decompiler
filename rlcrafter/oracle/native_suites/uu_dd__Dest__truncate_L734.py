"""Supplemental cases for uu_dd::Dest::truncate."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 24882
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::OpenOptionsExt;
use ::std::path::{Path, PathBuf};

fn write_file(dir: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let path = dir.join(name);
    ::std::fs::write(&path, bytes).unwrap();
    path
}

/// A read-write handle on `path` at `offset`.
fn open_at(path: &Path, offset: u64) -> File {
    let mut file = OpenOptions::new().read(true).write(true).open(path).unwrap();
    file.seek(SeekFrom::Start(offset)).unwrap();
    file
}

/// A read-only handle on `path` at `offset`.
fn reader_at(path: &Path, offset: u64) -> File {
    let mut file = File::open(path).unwrap();
    file.seek(SeekFrom::Start(offset)).unwrap();
    file
}

fn sealed_memfd(bytes: &[u8], seals: i32) -> File {
    let fd = unsafe { ::libc::memfd_create(c"rlcrafter-dd".as_ptr(), ::libc::MFD_CLOEXEC | ::libc::MFD_ALLOW_SEALING) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    ::std::assert_eq!(unsafe { ::libc::fcntl(fd, ::libc::F_ADD_SEALS, seals) }, 0, "F_ADD_SEALS");
    file
}

/// The bytes of the file behind `file`, read through a separate open file description.
fn contents(file: &File) -> Vec<u8> {
    ::std::fs::read(::std::format!("/proc/self/fd/{}", file.as_raw_fd())).unwrap()
}

fn set_nonblocking(file: &File) {
    let flags = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    ::std::assert_eq!(unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0,
        "F_SETFL O_NONBLOCK");
}

/// A pipe whose two ends are non-blocking.
fn pipe() -> (File, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let (reader, writer) = (File::from(OwnedFd::from(reader)), File::from(OwnedFd::from(writer)));
    set_nonblocking(&reader);
    set_nonblocking(&writer);
    (reader, writer)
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

fn file_of(dest: Dest) -> File {
    match dest {
        Dest::File(file, _) | Dest::Stdout(file) | Dest::Fifo(file) => file,
        Dest::Sink => ::std::panic!("Dest::Sink holds no file"),
    }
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
    'file_destination_truncates_at_the_current_offset_and_keeps_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"hello world");
    let mut dest = Dest::File(open_at(&path, 5), Density::Dense);
    expect_ok(dest.truncate(), "offset 5 of 11");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"hello", "file bytes");
    let mut file = file_of(dest);
    ::std::assert_eq!(file.stream_position().unwrap(), 5, "offset after the call");
    file.write_all(b"!").unwrap();
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"hello!", "bytes after writing at the kept offset");
    ''',
    'offsets_zero_and_end_of_file_empty_or_keep_the_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abcdef");
    let other = write_file(dir.path(), "other", b"abcdef");
    let mut at_zero = Dest::File(open_at(&path, 0), Density::Dense);
    expect_ok(at_zero.truncate(), "offset 0 of 6");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"", "bytes after truncating at offset 0");
    let mut at_end = Dest::File(open_at(&other, 6), Density::Sparse);
    expect_ok(at_end.truncate(), "offset 6 of 6");
    ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"abcdef", "bytes after truncating at the end");
    expect_ok(at_end.truncate(), "second call at offset 6 of 6");
    ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"abcdef", "bytes after the second call");
    let mut file = file_of(at_end);
    file.seek(SeekFrom::Start(2)).unwrap();
    let mut at_two = Dest::File(file, Density::Sparse);
    expect_ok(at_two.truncate(), "offset 2 of 6");
    ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"ab", "bytes after truncating at offset 2");
    ::std::assert_eq!(file_of(at_two).stream_position().unwrap(), 2, "offset after truncating at offset 2");
    ::std::assert_eq!(file_of(at_zero).stream_position().unwrap(), 0, "offset after truncating at offset 0");
    ''',
    'offsets_past_the_end_extend_the_file_with_zero_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abc");
    let mut dest = Dest::File(open_at(&path, 10), Density::Dense);
    expect_ok(dest.truncate(), "offset 10 of 3");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abc\0\0\0\0\0\0\0", "file bytes");
    let mut file = file_of(dest);
    ::std::assert_eq!(file.stream_position().unwrap(), 10, "offset after the call");
    file.write_all(b"Z").unwrap();
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abc\0\0\0\0\0\0\0Z", "bytes after writing at the kept offset");
    let other = write_file(dir.path(), "write-only", b"xy");
    let mut handle = OpenOptions::new().write(true).open(&other).unwrap();
    handle.seek(SeekFrom::Start(5)).unwrap();
    let mut sparse = Dest::File(handle, Density::Sparse);
    expect_ok(sparse.truncate(), "write-only handle at offset 5 of 2");
    ::std::assert_eq!(::std::fs::read(&other).unwrap(), b"xy\0\0\0", "write-only file bytes");
    ''',
    'append_handles_and_hard_links_share_the_truncation': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"0123456789");
    let linked = dir.path().join("hard-link");
    ::std::fs::hard_link(&path, &linked).unwrap();
    let mut handle = OpenOptions::new().append(true).open(&path).unwrap();
    handle.seek(SeekFrom::Start(4)).unwrap();
    let mut dest = Dest::File(handle, Density::Sparse);
    expect_ok(dest.truncate(), "append handle at offset 4 of 10");
    ::std::assert_eq!(::std::fs::read(&linked).unwrap(), b"0123", "bytes through the hard link");
    let mut file = file_of(dest);
    file.write_all(b"tail").unwrap();
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123tail", "bytes after an appended write");
    let mut fresh = Dest::File(OpenOptions::new().append(true).open(&linked).unwrap(), Density::Dense);
    expect_ok(fresh.truncate(), "fresh append handle at offset 0");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"", "bytes after the fresh append handle");
    ''',
    'stdout_fifo_and_sink_destinations_are_left_untouched': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abcdef");
    let mut stdout = Dest::Stdout(open_at(&path, 2));
    expect_ok(stdout.truncate(), "Stdout over a regular file at offset 2 of 6");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdef", "bytes after the Stdout call");
    let mut fifo = Dest::Fifo(open_at(&path, 1));
    expect_ok(fifo.truncate(), "Fifo over a regular file at offset 1 of 6");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdef", "bytes after the Fifo call");
    let mut sink = Dest::Sink;
    expect_ok(sink.truncate(), "Sink");
    let (mut reader, writer) = pipe();
    let mut stdout_pipe = Dest::Stdout(writer);
    expect_ok(stdout_pipe.truncate(), "Stdout over a pipe");
    let (_fifo_reader, fifo_writer) = pipe();
    let mut fifo_pipe = Dest::Fifo(fifo_writer);
    expect_ok(fifo_pipe.truncate(), "Fifo over a pipe");
    let mut stdout_read_only = Dest::Stdout(reader_at(&path, 3));
    expect_ok(stdout_read_only.truncate(), "Stdout over a read-only handle");
    ::std::assert_eq!(file_of(stdout).stream_position().unwrap(), 2, "Stdout offset");
    ::std::assert_eq!(file_of(fifo).stream_position().unwrap(), 1, "Fifo offset");
    ::std::assert_eq!(file_of(stdout_read_only).stream_position().unwrap(), 3, "read-only Stdout offset");
    let mut writer = file_of(stdout_pipe);
    writer.write_all(b"still open").unwrap();
    ::std::assert_eq!(drain(&mut reader), b"still open", "pipe bytes after the Stdout call");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdef", "file bytes");
    ''',
    'read_only_regular_files_report_einval_and_keep_their_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"keep these bytes");
    let mut dest = Dest::File(reader_at(&path, 4), Density::Dense);
    expect_os_error(dest.truncate(), ::libc::EINVAL, "Invalid argument", "read-only handle at offset 4 of 16");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"keep these bytes", "bytes after the failed call");
    ::std::assert_eq!(file_of(dest).stream_position().unwrap(), 4, "offset after the failed call");
    let mut past_end = Dest::File(reader_at(&path, 40), Density::Sparse);
    expect_os_error(past_end.truncate(), ::libc::EINVAL, "Invalid argument", "read-only handle at offset 40 of 16");
    let mut at_end = Dest::File(reader_at(&path, 16), Density::Dense);
    expect_os_error(at_end.truncate(), ::libc::EINVAL, "Invalid argument", "read-only handle at offset 16 of 16");
    let memfd = sealed_memfd(b"memfd bytes", 0);
    let mut memfd_read_only = Dest::File(File::open(::std::format!("/proc/self/fd/{}", memfd.as_raw_fd())).unwrap(),
        Density::Dense);
    expect_os_error(memfd_read_only.truncate(), ::libc::EINVAL, "Invalid argument", "read-only memfd handle at offset 0");
    ::std::assert_eq!(contents(&memfd), b"memfd bytes", "memfd bytes");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 16, "file length");
    ''',
    'sealed_memfds_report_eperm_in_the_sealed_direction': r'''
    let mut shrink_sealed = sealed_memfd(b"abcdef", ::libc::F_SEAL_SHRINK);
    shrink_sealed.seek(SeekFrom::Start(2)).unwrap();
    let mut dest = Dest::File(shrink_sealed, Density::Dense);
    expect_os_error(dest.truncate(), ::libc::EPERM, "Operation not permitted", "F_SEAL_SHRINK, offset 2 of 6");
    let mut file = file_of(dest);
    ::std::assert_eq!(contents(&file), b"abcdef", "shrink-sealed bytes after the failed call");
    ::std::assert_eq!(file.stream_position().unwrap(), 2, "shrink-sealed offset after the failed call");
    file.seek(SeekFrom::Start(9)).unwrap();
    let mut growing = Dest::File(file, Density::Sparse);
    expect_ok(growing.truncate(), "F_SEAL_SHRINK, offset 9 of 6");
    ::std::assert_eq!(contents(&file_of(growing)), b"abcdef\0\0\0", "shrink-sealed bytes after growing");
    let mut grow_sealed = sealed_memfd(b"abcdef", ::libc::F_SEAL_GROW);
    grow_sealed.seek(SeekFrom::Start(9)).unwrap();
    let mut dest = Dest::File(grow_sealed, Density::Dense);
    expect_os_error(dest.truncate(), ::libc::EPERM, "Operation not permitted", "F_SEAL_GROW, offset 9 of 6");
    let mut file = file_of(dest);
    ::std::assert_eq!(contents(&file), b"abcdef", "grow-sealed bytes after the failed call");
    file.seek(SeekFrom::Start(2)).unwrap();
    let mut shrinking = Dest::File(file, Density::Dense);
    expect_ok(shrinking.truncate(), "F_SEAL_GROW, offset 2 of 6");
    ::std::assert_eq!(contents(&file_of(shrinking)), b"ab", "grow-sealed bytes after shrinking");
    ''',
    'special_files_ignore_the_truncate_error': r'''
    let mut zero = Dest::File(OpenOptions::new().write(true).open("/dev/zero").unwrap(), Density::Dense);
    expect_ok(zero.truncate(), "/dev/zero opened for writing");
    let mut full = Dest::File(OpenOptions::new().write(true).open("/dev/full").unwrap(), Density::Sparse);
    expect_ok(full.truncate(), "/dev/full opened for writing");
    let mut null_read_only = Dest::File(File::open("/dev/null").unwrap(), Density::Dense);
    expect_ok(null_read_only.truncate(), "/dev/null opened read-only");
    let mut null_read_write = Dest::File(OpenOptions::new().read(true).write(true).open("/dev/null").unwrap(),
        Density::Sparse);
    expect_ok(null_read_write.truncate(), "/dev/null opened for reading and writing");
    let mut file = file_of(full);
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "/dev/full offset");
    ::std::assert_eq!(file.write(b"x").map_err(|error| error.raw_os_error()), Err(Some(::libc::ENOSPC)),
        "/dev/full write after the call");
    ''',
    'offset_query_failures_are_reported': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (mut reader, writer) = pipe();
    let mut pipe_dest = Dest::File(writer, Density::Dense);
    expect_os_error(pipe_dest.truncate(), ::libc::ESPIPE, "Illegal seek", "pipe write end");
    let (left, _right) = ::std::os::unix::net::UnixStream::pair().unwrap();
    left.set_nonblocking(true).unwrap();
    let mut socket = Dest::File(File::from(OwnedFd::from(left)), Density::Sparse);
    expect_os_error(socket.truncate(), ::libc::ESPIPE, "Illegal seek", "UNIX-domain socket");
    let path = write_file(dir.path(), "path-only", b"path-only bytes");
    let handle = OpenOptions::new().read(true).custom_flags(::libc::O_PATH).open(&path).unwrap();
    let mut path_only = Dest::File(handle, Density::Dense);
    expect_os_error(path_only.truncate(), ::libc::EBADF, "Bad file descriptor", "O_PATH handle");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"path-only bytes", "file bytes");
    let mut writer = file_of(pipe_dest);
    writer.write_all(b"ok").unwrap();
    ::std::assert_eq!(drain(&mut reader), b"ok", "pipe bytes after the call");
    ''',
    'calls_print_nothing_and_keep_the_exit_code': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"0123456789");
    let read_only = write_file(dir.path(), "read-only", b"read-only bytes");
    let mut dest = Dest::File(open_at(&path, 4), Density::Dense);
    let mut failing = Dest::File(reader_at(&read_only, 2), Density::Sparse);
    let exit_code = ::uucore::error::get_exit_code();
    let (results, stderr) = capture_stderr(dir.path(), || {
        [dest.truncate(), dest.truncate(), failing.truncate(), Dest::Sink.truncate()]
    });
    let [first, second, third, fourth] = results;
    expect_ok(first, "first call at offset 4 of 10");
    expect_ok(second, "second call at offset 4");
    expect_os_error(third, ::libc::EINVAL, "Invalid argument", "read-only handle");
    expect_ok(fourth, "Sink");
    ::std::assert_eq!(stderr, "", "standard error");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123", "file bytes");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "read-only file bytes");
    ''',
}
