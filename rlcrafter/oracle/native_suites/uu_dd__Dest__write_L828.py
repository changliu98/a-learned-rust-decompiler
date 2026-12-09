"""Supplemental cases for uu_dd::Dest::write (the Write implementation of Dest)."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 28374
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

/// A read-write handle on `path` at `offset`.
fn open_at(path: &Path, offset: u64) -> File {
    let mut file = OpenOptions::new().read(true).write(true).open(path).unwrap();
    file.seek(SeekFrom::Start(offset)).unwrap();
    file
}

fn write_only(path: &str) -> File {
    OpenOptions::new().write(true).open(path).unwrap()
}

fn memfd(bytes: &[u8]) -> File {
    let fd = unsafe { ::libc::memfd_create(c"rlcrafter-dd".as_ptr(), ::libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    file.rewind().unwrap();
    file
}

fn eventfd() -> File {
    let fd = unsafe { ::libc::eventfd(0, ::libc::EFD_CLOEXEC | ::libc::EFD_NONBLOCK) };
    ::std::assert!(fd >= 0, "eventfd");
    File::from(unsafe { OwnedFd::from_raw_fd(fd) })
}

/// The bytes of the file behind `file`, read through a separate open file description.
fn contents(file: &File) -> Vec<u8> {
    ::std::fs::read(::std::format!("/proc/self/fd/{}", file.as_raw_fd())).unwrap()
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

/// A pipe whose write end is non-blocking.
fn pipe() -> (File, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let writer = File::from(OwnedFd::from(writer));
    set_nonblocking(&writer);
    (File::from(OwnedFd::from(reader)), writer)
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

fn expect_written(result: ::std::io::Result<usize>, expected: usize, label: &str) {
    match result {
        Ok(count) => ::std::assert_eq!(count, expected, "{label}: returned count"),
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
}

fn expect_os_error(result: ::std::io::Result<usize>, code: i32, text: &str, label: &str) {
    let error = match result {
        Ok(count) => ::std::panic!("{label}: returned Ok({count})"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(code), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), ::std::io::Error::from_raw_os_error(code).kind(), "{label}: error kind");
    ::std::assert_eq!(error.to_string(), ::std::format!("{text} (os error {code})"), "{label}: error text");
    ::std::assert!(error.get_ref().is_none(), "{label}: error has a custom payload");
}
'''
CASES = {
    'dense_file_writes_every_byte_at_the_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"0123456789");
    let mut dest = Dest::File(open_at(&path, 2), Density::Dense);
    expect_written(dest.write(b"abc"), 3, "abc at offset 2");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"01abc56789", "bytes after abc");
    expect_written(dest.write(&[0, 0]), 2, "two zero bytes at offset 5");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"01abc\0\0789", "bytes after the zero bytes");
    expect_written(dest.write(b""), 0, "empty buffer at offset 7");
    expect_written(dest.write(b"XYZW"), 4, "XYZW at offset 7 of 10");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"01abc\0\0XYZW", "bytes after XYZW");
    ::std::assert_eq!(file_of(dest).stream_position().unwrap(), 11, "offset after the writes");
    ''',
    'sparse_file_seeks_over_zero_buffers_without_writing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abcdef");
    let mut dest = Dest::File(open_at(&path, 1), Density::Sparse);
    expect_written(dest.write(&[0, 0, 0]), 3, "three zero bytes at offset 1");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdef", "bytes under the skipped zero bytes");
    expect_written(dest.write(b"Z"), 1, "Z at offset 4");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdZf", "bytes after Z");
    expect_written(dest.write(&[]), 0, "empty buffer at offset 5");
    expect_written(dest.write(&[0]), 1, "one zero byte at offset 5");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcdZf", "bytes after the last zero byte");
    ::std::assert_eq!(file_of(dest).stream_position().unwrap(), 6, "offset after the writes");
    ''',
    'sparse_zero_buffers_past_the_end_leave_a_hole': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abc");
    let mut dest = Dest::File(open_at(&path, 3), Density::Sparse);
    expect_written(dest.write(&[0; 5]), 5, "five zero bytes at the end");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 3, "length after the zero bytes");
    expect_written(dest.write(b"!"), 1, "! at offset 8");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abc\0\0\0\0\0!", "bytes after !");
    expect_written(dest.write(&::std::vec![0u8; 1 << 20]), 1 << 20, "1 MiB of zero bytes at offset 9");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 9, "length after 1 MiB of zero bytes");
    ::std::assert_eq!(file_of(dest).stream_position().unwrap(), 9 + (1 << 20), "offset after the writes");
    ''',
    'sparse_file_writes_buffers_with_any_nonzero_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abcdefgh");
    let mut dest = Dest::File(open_at(&path, 0), Density::Sparse);
    expect_written(dest.write(b"\0\0x\0"), 4, "zero, zero, x, zero at offset 0");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"\0\0x\0efgh", "bytes after the first buffer");
    expect_written(dest.write(&[0, 0, 0, 1]), 4, "three zero bytes and a 1 at offset 4");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"\0\0x\0\0\0\0\x01", "bytes after the second buffer");
    expect_written(dest.write(&[0x80]), 1, "0x80 at offset 8");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"\0\0x\0\0\0\0\x01\x80", "bytes after 0x80");
    ''',
    'zero_buffers_reach_dev_full_only_through_writes': r'''
    let mut sparse = Dest::File(write_only("/dev/full"), Density::Sparse);
    expect_written(sparse.write(&[0; 4096]), 4096, "sparse /dev/full, 4096 zero bytes");
    expect_written(sparse.write(&[]), 0, "sparse /dev/full, empty buffer");
    expect_os_error(sparse.write(&[0, 1]), ::libc::ENOSPC, "No space left on device", "sparse /dev/full, zero and 1");
    let mut dense = Dest::File(write_only("/dev/full"), Density::Dense);
    expect_os_error(dense.write(&[0; 4]), ::libc::ENOSPC, "No space left on device", "dense /dev/full, zero bytes");
    expect_os_error(dense.write(&[]), ::libc::ENOSPC, "No space left on device", "dense /dev/full, empty buffer");
    let mut stdout = Dest::Stdout(write_only("/dev/full"));
    expect_os_error(stdout.write(&[0; 4]), ::libc::ENOSPC, "No space left on device", "Stdout /dev/full, zero bytes");
    let mut fifo = Dest::Fifo(write_only("/dev/full"));
    expect_os_error(fifo.write(&[]), ::libc::ENOSPC, "No space left on device", "Fifo /dev/full, empty buffer");
    let mut null = Dest::File(write_only("/dev/null"), Density::Dense);
    expect_written(null.write(b"discarded"), 9, "dense /dev/null");
    ''',
    'sparse_zero_buffers_on_pipes_report_espipe': r'''
    let (mut reader, writer) = pipe();
    let mut sparse = Dest::File(writer, Density::Sparse);
    expect_os_error(sparse.write(&[0; 3]), ::libc::ESPIPE, "Illegal seek", "sparse pipe, three zero bytes");
    expect_os_error(sparse.write(&[]), ::libc::ESPIPE, "Illegal seek", "sparse pipe, empty buffer");
    expect_written(sparse.write(b"ab"), 2, "sparse pipe, ab");
    ::std::assert_eq!(drain(&mut reader), b"ab", "pipe bytes after the sparse writes");
    let mut dense = Dest::File(file_of(sparse), Density::Dense);
    expect_written(dense.write(&[0; 3]), 3, "dense pipe, three zero bytes");
    expect_written(dense.write(&[]), 0, "dense pipe, empty buffer");
    ::std::assert_eq!(drain(&mut reader), [0, 0, 0], "pipe bytes after the dense writes");
    ''',
    'sparse_seek_failures_are_reported_and_keep_the_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut file = memfd(b"memfd");
    file.seek(SeekFrom::Start(I64_MAX - 1)).unwrap();
    let mut dest = Dest::File(file, Density::Sparse);
    expect_os_error(dest.write(&[0, 0]), ::libc::EINVAL, "Invalid argument", "two zero bytes at offset i64::MAX - 1");
    expect_written(dest.write(&[0]), 1, "one zero byte at offset i64::MAX - 1");
    let mut file = file_of(dest);
    ::std::assert_eq!(file.stream_position().unwrap(), I64_MAX, "offset after the writes");
    ::std::assert_eq!(contents(&file), b"memfd", "memfd bytes");
    let path = write_file(dir.path(), "path-only", b"path-only bytes");
    let handle = OpenOptions::new().read(true).custom_flags(::libc::O_PATH).open(&path).unwrap();
    let mut path_only = Dest::File(handle, Density::Sparse);
    expect_os_error(path_only.write(&[0; 2]), ::libc::EBADF, "Bad file descriptor", "O_PATH handle, two zero bytes");
    expect_os_error(path_only.write(b"x"), ::libc::EBADF, "Bad file descriptor", "O_PATH handle, one byte");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"path-only bytes", "file bytes");
    ''',
    'stdout_and_fifo_destinations_write_zero_bytes_as_data': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abcdef");
    let mut stdout = Dest::Stdout(open_at(&path, 0));
    expect_written(stdout.write(&[0; 4]), 4, "Stdout over a regular file, four zero bytes at offset 0");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"\0\0\0\0ef", "bytes after the Stdout write");
    let mut fifo = Dest::Fifo(open_at(&path, 4));
    expect_written(fifo.write(b"xy"), 2, "Fifo over a regular file, xy at offset 4");
    expect_written(fifo.write(&[0]), 1, "Fifo over a regular file, one zero byte at offset 6");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"\0\0\0\0xy\0", "bytes after the Fifo writes");
    ::std::assert_eq!(file_of(stdout).stream_position().unwrap(), 4, "Stdout offset");
    ::std::assert_eq!(file_of(fifo).stream_position().unwrap(), 7, "Fifo offset");
    let (mut reader, writer) = pipe();
    let mut stdout_pipe = Dest::Stdout(writer);
    expect_written(stdout_pipe.write(&[0; 3]), 3, "Stdout over a pipe, three zero bytes");
    expect_written(stdout_pipe.write(&[]), 0, "Stdout over a pipe, empty buffer");
    let mut fifo_pipe = Dest::Fifo(file_of(stdout_pipe));
    expect_written(fifo_pipe.write(&[0, 7]), 2, "Fifo over a pipe, zero and 7");
    ::std::assert_eq!(drain(&mut reader), [0, 0, 0, 0, 7], "pipe bytes");
    ''',
    'sink_reports_every_buffer_written': r'''
    let mut sink = Dest::Sink;
    expect_written(sink.write(b"abc"), 3, "abc");
    expect_written(sink.write(&[]), 0, "empty buffer");
    expect_written(sink.write(&[0; 4096]), 4096, "4096 zero bytes");
    expect_written(sink.write(&::std::vec![0xff; 1 << 20]), 1 << 20, "1 MiB of 0xff bytes");
    expect_written(Dest::Sink.write(&[1]), 1, "one byte through a second Sink");
    ''',
    'write_errors_are_returned_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "read-only", b"read-only bytes");
    let mut dense = Dest::File(File::open(&path).unwrap(), Density::Dense);
    expect_os_error(dense.write(b"x"), ::libc::EBADF, "Bad file descriptor", "dense write on a read-only handle");
    let mut sparse = Dest::File(File::open(&path).unwrap(), Density::Sparse);
    expect_os_error(sparse.write(b"\0x"), ::libc::EBADF, "Bad file descriptor", "sparse write of a nonzero buffer on a read-only handle");
    expect_written(sparse.write(&[0; 2]), 2, "sparse write of zero bytes on a read-only handle");
    ::std::assert_eq!(file_of(sparse).stream_position().unwrap(), 2, "read-only handle offset after the sparse writes");
    let mut stdout = Dest::Stdout(File::open(&path).unwrap());
    expect_os_error(stdout.write(b"x"), ::libc::EBADF, "Bad file descriptor", "Stdout write on a read-only handle");
    let mut fifo = Dest::Fifo(File::open(&path).unwrap());
    expect_os_error(fifo.write(&[0]), ::libc::EBADF, "Bad file descriptor", "Fifo write of a zero byte on a read-only handle");
    let mut dense_empty = Dest::File(File::open(&path).unwrap(), Density::Dense);
    expect_os_error(dense_empty.write(&[]), ::libc::EBADF, "Bad file descriptor", "dense empty buffer on a read-only handle");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"read-only bytes", "file bytes");
    ''',
    'einval_write_errors_without_o_direct_are_returned': r'''
    let event = eventfd();
    let flags = status_flags(&event);
    let mut dense = Dest::File(event, Density::Dense);
    expect_os_error(dense.write(b"abc"), ::libc::EINVAL, "Invalid argument", "dense 3-byte eventfd write");
    expect_os_error(dense.write(&u64::MAX.to_ne_bytes()), ::libc::EINVAL, "Invalid argument",
        "dense eventfd write of u64::MAX");
    let event = file_of(dense);
    ::std::assert_eq!(status_flags(&event), flags, "eventfd status flags after the failed writes");
    let mut sparse = Dest::File(event, Density::Sparse);
    expect_os_error(sparse.write(b"abc"), ::libc::EINVAL, "Invalid argument", "sparse 3-byte eventfd write");
    expect_written(sparse.write(&5u64.to_ne_bytes()), 8, "sparse eventfd write of 5");
    let mut event = file_of(sparse);
    let mut counter = [0u8; 8];
    ::std::assert_eq!(event.read(&mut counter).unwrap(), 8, "eventfd read length");
    ::std::assert_eq!(u64::from_ne_bytes(counter), 5, "eventfd counter");
    let mut stdout = Dest::Stdout(eventfd());
    expect_os_error(stdout.write(b"abc"), ::libc::EINVAL, "Invalid argument", "Stdout 3-byte eventfd write");
    let mut fifo = Dest::Fifo(eventfd());
    expect_os_error(fifo.write(b"abcd"), ::libc::EINVAL, "Invalid argument", "Fifo 4-byte eventfd write");
    ''',
    'nonblocking_pipe_writes_return_the_single_write_count': r'''
    let (mut reader, writer) = pipe();
    ::std::assert_eq!(unsafe { ::libc::fcntl(writer.as_raw_fd(), ::libc::F_SETPIPE_SZ, 4096) }, 4096, "F_SETPIPE_SZ");
    let mut fifo = Dest::Fifo(writer);
    expect_written(fifo.write(&[b'x'; 10_000]), 4096, "Fifo, 10000 bytes into an empty 4096-byte pipe");
    expect_os_error(fifo.write(b"y"), ::libc::EAGAIN, "Resource temporarily unavailable", "Fifo, one byte into the full pipe");
    ::std::assert_eq!(drain(&mut reader), [b'x'; 4096], "pipe bytes after the Fifo writes");
    let mut dense = Dest::File(file_of(fifo), Density::Dense);
    expect_written(dense.write(&[b'z'; 5000]), 4096, "dense File, 5000 bytes into an empty 4096-byte pipe");
    expect_os_error(dense.write(&[0]), ::libc::EAGAIN, "Resource temporarily unavailable", "dense File, one byte into the full pipe");
    let mut stdout = Dest::Stdout(file_of(dense));
    expect_os_error(stdout.write(&[1]), ::libc::EAGAIN, "Resource temporarily unavailable", "Stdout, one byte into the full pipe");
    ::std::assert_eq!(drain(&mut reader), [b'z'; 4096], "pipe bytes after the File writes");
    let mut sparse = Dest::File(file_of(stdout), Density::Sparse);
    expect_written(sparse.write(&[b'w'; 4097]), 4096, "sparse File, 4097 bytes into an empty 4096-byte pipe");
    ::std::assert_eq!(drain(&mut reader), [b'w'; 4096], "pipe bytes after the sparse write");
    ''',
    'append_handles_append_written_bytes_and_seek_over_sparse_zeros': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "output", b"abc");
    let handle = OpenOptions::new().append(true).open(&path).unwrap();
    let mut dest = Dest::File(handle, Density::Sparse);
    expect_written(dest.write(&[0; 4]), 4, "sparse append handle, four zero bytes at offset 0");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abc", "bytes after the zero bytes");
    expect_written(dest.write(b"de"), 2, "sparse append handle, de");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcde", "bytes after de");
    let mut dense = Dest::File(file_of(dest), Density::Dense);
    expect_written(dense.write(&[0; 2]), 2, "dense append handle, two zero bytes");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"abcde\0\0", "bytes after the dense zero bytes");
    ::std::assert_eq!(file_of(dense).stream_position().unwrap(), 7, "offset after the writes");
    ''',
}
