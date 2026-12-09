"""Supplemental cases for uu_dd::Source::read (the Read implementation of Source)."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 12533
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::OpenOptionsExt;
use ::std::path::{Path, PathBuf};

/// The byte every read buffer starts with.
const FILL: u8 = 0xa5;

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

fn set_nonblocking(file: &File) {
    let flags = unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    ::std::assert_eq!(unsafe { ::libc::fcntl(file.as_raw_fd(), ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0,
        "F_SETFL O_NONBLOCK");
}

fn into_file(source: Source) -> File {
    match source {
        Source::File(file) | Source::StdinFile(file) | Source::Fifo(file) => file,
    }
}

/// Reads through the target into `len` FILL bytes; returns the result and the whole buffer.
fn read_into(source: &mut Source, len: usize) -> (::std::io::Result<usize>, Vec<u8>) {
    let mut buffer = ::std::vec![FILL; len];
    let result = source.read(&mut buffer);
    (result, buffer)
}

fn same_bytes(actual: &[u8], expected: &[u8], label: &str) {
    if actual.len() <= 64 && expected.len() <= 64 {
        ::std::assert_eq!(actual, expected, "{label}");
    } else {
        let first = actual.iter().zip(expected).position(|(left, right)| left != right);
        ::std::assert!(actual == expected, "{label}: {} bytes, expected {}; first differing index {first:?}",
            actual.len(), expected.len());
    }
}

fn expect_read(source: &mut Source, len: usize, expected: &[u8], label: &str) {
    let (result, buffer) = read_into(source, len);
    let count = match result {
        Ok(count) => count,
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    };
    ::std::assert_eq!(count, expected.len(), "{label}: returned count");
    same_bytes(&buffer[..count], expected, &::std::format!("{label}: bytes read"));
    ::std::assert!(buffer[count..].iter().all(|&byte| byte == FILL), "{label}: buffer bytes past the count");
}

fn expect_read_error(source: &mut Source, len: usize, code: i32, text: &str, label: &str) {
    let (result, buffer) = read_into(source, len);
    let error = match result {
        Ok(count) => ::std::panic!("{label}: returned Ok({count})"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(code), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), ::std::io::Error::from_raw_os_error(code).kind(), "{label}: error kind");
    ::std::assert_eq!(error.to_string(), ::std::format!("{text} (os error {code})"), "{label}: error text");
    ::std::assert!(error.get_ref().is_none(), "{label}: error has a custom payload");
    ::std::assert!(buffer.iter().all(|&byte| byte == FILL), "{label}: buffer bytes");
}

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
'''
CASES = {
    'file_source_reads_from_the_offset_and_advances_the_shared_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"0123456789");
    let handle = reader_at(&path, 2);
    let mut shared = handle.try_clone().unwrap();
    let mut source = Source::File(handle);
    expect_read(&mut source, 4, b"2345", "4-byte buffer at offset 2");
    ::std::assert_eq!(shared.stream_position().unwrap(), 6, "shared offset after 4 bytes");
    expect_read(&mut source, 3, b"678", "3-byte buffer at offset 6");
    expect_read(&mut source, 8, b"9", "8-byte buffer at offset 9 of 10");
    expect_read(&mut source, 8, b"", "8-byte buffer at the end");
    ::std::assert_eq!(shared.stream_position().unwrap(), 10, "shared offset at the end");
    shared.seek(SeekFrom::Start(1)).unwrap();
    expect_read(&mut source, 2, b"12", "2-byte buffer after the shared handle moved to offset 1");
    ::std::assert_eq!(shared.stream_position().unwrap(), 3, "shared offset after the last read");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"0123456789", "file bytes");
    ''',
    'empty_buffers_return_zero_and_still_reach_the_kernel': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"abcdef");
    let mut file_source = Source::File(reader_at(&path, 3));
    expect_read(&mut file_source, 0, b"", "File source, empty buffer at offset 3");
    let mut stdin_source = Source::StdinFile(reader_at(&path, 1));
    expect_read(&mut stdin_source, 0, b"", "StdinFile source, empty buffer at offset 1");
    let (reader, _writer) = pipe();
    set_nonblocking(&reader);
    let mut fifo = Source::Fifo(reader);
    expect_read(&mut fifo, 0, b"", "Fifo source, empty buffer on an empty non-blocking pipe");
    expect_read(&mut file_source, 3, b"def", "File source after the empty read");
    expect_read(&mut stdin_source, 2, b"bc", "StdinFile source after the empty read");
    let mut write_only = Source::File(OpenOptions::new().write(true).open(&path).unwrap());
    expect_read_error(&mut write_only, 0, ::libc::EBADF, "Bad file descriptor",
        "File source, empty buffer on a write-only handle");
    let (_reader, writer) = pipe();
    let mut write_end = Source::Fifo(writer);
    expect_read_error(&mut write_end, 0, ::libc::EBADF, "Bad file descriptor",
        "Fifo source, empty buffer on a pipe write end");
    ''',
    'stdin_file_and_fifo_sources_read_regular_files_from_their_offsets': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"standard input data");
    let mut stdin_source = Source::StdinFile(reader_at(&path, 9));
    expect_read(&mut stdin_source, 5, b"input", "StdinFile source, 5 bytes at offset 9");
    let mut fifo_source = Source::Fifo(reader_at(&path, 0));
    expect_read(&mut fifo_source, 8, b"standard", "Fifo source, 8 bytes at offset 0");
    expect_read(&mut stdin_source, 32, b" data", "StdinFile source, 32-byte buffer at offset 14");
    expect_read(&mut stdin_source, 32, b"", "StdinFile source at the end");
    expect_read(&mut fifo_source, 1, b" ", "Fifo source, 1 byte at offset 8");
    let mut memfd_source = Source::StdinFile(memfd(b"memfd bytes"));
    expect_read(&mut memfd_source, 5, b"memfd", "StdinFile source over a memfd");
    ::std::assert_eq!(into_file(fifo_source).stream_position().unwrap(), 9, "Fifo source offset");
    ::std::assert_eq!(into_file(stdin_source).stream_position().unwrap(), 19, "StdinFile source offset");
    ::std::assert_eq!(into_file(memfd_source).stream_position().unwrap(), 5, "memfd offset");
    ''',
    'fifo_source_returns_the_bytes_queued_in_a_pipe': r'''
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"abc").unwrap();
    writer.write_all(b"defg").unwrap();
    let mut source = Source::Fifo(reader);
    expect_read(&mut source, 16, b"abcdefg", "16-byte buffer, two queued writes");
    expect_read_error(&mut source, 16, ::libc::EAGAIN, "Resource temporarily unavailable",
        "empty non-blocking pipe with an open writer");
    writer.write_all(b"hij").unwrap();
    expect_read(&mut source, 2, b"hi", "2-byte buffer, 3 queued bytes");
    expect_read(&mut source, 2, b"j", "2-byte buffer, 1 queued byte");
    ::std::mem::drop(writer);
    expect_read(&mut source, 4, b"", "4-byte buffer after the writer closed");
    ''',
    'stdin_file_and_file_sources_read_pipes_up_to_the_buffer_length': r'''
    let (reader, mut writer) = pipe();
    writer.write_all(b"0123456789").unwrap();
    ::std::mem::drop(writer);
    let mut stdin_source = Source::StdinFile(reader);
    expect_read(&mut stdin_source, 4, b"0123", "StdinFile source, 4 of 10 queued bytes");
    expect_read(&mut stdin_source, 100, b"456789", "StdinFile source, the remaining 6 bytes");
    expect_read(&mut stdin_source, 100, b"", "StdinFile source, closed and empty pipe");
    let (reader, mut writer) = pipe();
    set_nonblocking(&reader);
    writer.write_all(b"xyz").unwrap();
    let mut file_source = Source::File(reader);
    expect_read(&mut file_source, 8, b"xyz", "File source, 3 queued bytes");
    expect_read_error(&mut file_source, 8, ::libc::EAGAIN, "Resource temporarily unavailable",
        "File source, empty non-blocking pipe");
    writer.write_all(b"!").unwrap();
    expect_read(&mut file_source, 8, b"!", "File source, 1 byte written after the error");
    let mut reader = into_file(file_source);
    writer.write_all(b"tail").unwrap();
    ::std::assert_eq!(drain(&mut reader), b"tail", "pipe bytes after the reads");
    ''',
    'read_errors_are_returned_as_os_errors_and_leave_the_buffer': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"bytes");
    let mut write_only = Source::File(OpenOptions::new().write(true).open(&path).unwrap());
    expect_read_error(&mut write_only, 4, ::libc::EBADF, "Bad file descriptor", "File source, write-only handle");
    let mut append_only = Source::StdinFile(OpenOptions::new().append(true).open(&path).unwrap());
    expect_read_error(&mut append_only, 4, ::libc::EBADF, "Bad file descriptor", "StdinFile source, append-only handle");
    let path_only = OpenOptions::new().read(true).custom_flags(::libc::O_PATH).open(&path).unwrap();
    let mut fifo_path_only = Source::Fifo(path_only);
    expect_read_error(&mut fifo_path_only, 4, ::libc::EBADF, "Bad file descriptor", "Fifo source, O_PATH handle");
    let mut directory = Source::File(File::open(dir.path()).unwrap());
    expect_read_error(&mut directory, 4, ::libc::EISDIR, "Is a directory", "File source, directory handle");
    let mut stdin_directory = Source::StdinFile(File::open(dir.path()).unwrap());
    expect_read_error(&mut stdin_directory, 1, ::libc::EISDIR, "Is a directory", "StdinFile source, directory handle");
    let (_reader, writer) = pipe();
    let mut write_end = Source::Fifo(writer);
    expect_read_error(&mut write_end, 4, ::libc::EBADF, "Bad file descriptor", "Fifo source, pipe write end");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"bytes", "file bytes");
    ''',
    'reads_at_or_past_the_end_return_zero_and_keep_the_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = write_file(dir.path(), "input", b"abc");
    let empty = write_file(dir.path(), "empty", b"");
    let mut at_end = Source::File(reader_at(&path, 3));
    expect_read(&mut at_end, 4, b"", "File source at offset 3 of 3");
    let mut past_end = Source::StdinFile(reader_at(&path, 100));
    expect_read(&mut past_end, 4, b"", "StdinFile source at offset 100 of 3");
    expect_read(&mut past_end, 1, b"", "StdinFile source, second read at offset 100");
    let mut empty_source = Source::Fifo(File::open(&empty).unwrap());
    expect_read(&mut empty_source, 1, b"", "Fifo source over an empty file");
    ::std::assert_eq!(into_file(past_end).stream_position().unwrap(), 100, "offset past the end");
    ::std::assert_eq!(into_file(at_end).stream_position().unwrap(), 3, "offset at the end");
    ::std::assert_eq!(into_file(empty_source).stream_position().unwrap(), 0, "empty-file offset");
    ''',
    'large_buffers_receive_every_remaining_byte': r'''
    let pattern: Vec<u8> = (0..70_000u32).map(|index| (index % 251) as u8).collect();
    let mut source = Source::File(memfd(&pattern));
    expect_read(&mut source, 100_000, &pattern, "100000-byte buffer over 70000 bytes");
    let mut handle = into_file(source);
    ::std::assert_eq!(handle.stream_position().unwrap(), 70_000, "offset after the read");
    handle.seek(SeekFrom::Start(69_999)).unwrap();
    let mut last = Source::StdinFile(handle);
    expect_read(&mut last, 100_000, &pattern[69_999..], "100000-byte buffer over the last byte");
    let mut exact = Source::Fifo(memfd(&pattern));
    expect_read(&mut exact, 70_000, &pattern, "buffer of exactly 70000 bytes");
    expect_read(&mut exact, 1, b"", "1-byte buffer after the exact read");
    ''',
    'character_devices_are_read_through_every_variant': r'''
    let mut zero = Source::StdinFile(File::open("/dev/zero").unwrap());
    expect_read(&mut zero, 5, &[0; 5], "StdinFile source over /dev/zero, 5 bytes");
    let mut full = Source::File(File::open("/dev/full").unwrap());
    expect_read(&mut full, 3, &[0; 3], "File source over /dev/full, 3 bytes");
    let mut null = Source::Fifo(File::open("/dev/null").unwrap());
    expect_read(&mut null, 16, b"", "Fifo source over /dev/null");
    expect_read(&mut zero, 4097, &[0; 4097], "StdinFile source over /dev/zero, 4097 bytes");
    expect_read(&mut null, 0, b"", "Fifo source over /dev/null, empty buffer");
    ''',
}
