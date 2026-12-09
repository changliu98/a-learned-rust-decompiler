"""Supplemental cases for uu_split::platform::Writer::flush."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/mod.rs'
START = 1075
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, PipeReader, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, OwnedFd, RawFd};
use ::std::path::Path;
use ::uucore::libc;

const PAGE: usize = 4096;

fn fd_flags(fd: RawFd, command: libc::c_int) -> libc::c_int {
    let value = unsafe { libc::fcntl(fd, command) };
    ::std::assert!(value >= 0, "fcntl({fd}, {command})");
    value
}

fn set_nonblocking(fd: RawFd) {
    let flags = fd_flags(fd, libc::F_GETFL);
    ::std::assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) }, 0,
        "F_SETFL on descriptor {fd}");
}

/// A pipe holding at most one page, with both ends non-blocking; the write end as a File.
fn page_pipe() -> (PipeReader, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let capacity = unsafe { libc::fcntl(writer.as_raw_fd(), libc::F_SETPIPE_SZ, PAGE as libc::c_int) };
    ::std::assert_eq!(capacity, PAGE as libc::c_int, "pipe capacity");
    set_nonblocking(reader.as_raw_fd());
    set_nonblocking(writer.as_raw_fd());
    (reader, File::from(OwnedFd::from(writer)))
}

/// The bytes available on a non-blocking reader, and whether it reported end of file.
fn drain(reader: &mut PipeReader) -> (Vec<u8>, bool) {
    let mut bytes = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => return (bytes, true),
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => return (bytes, false),
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
}

/// A file holding `contents`, opened for reading and writing at offset 0.
fn read_write(path: &Path, contents: &[u8]) -> File {
    ::std::fs::write(path, contents).unwrap();
    OpenOptions::new().read(true).write(true).open(path).unwrap()
}

fn file_of(writer: &mut Writer) -> &mut File {
    match writer {
        Writer::File(file) => file,
        Writer::Filter(_) => ::std::panic!("expected Writer::File"),
    }
}

fn flushed(result: ::std::io::Result<()>) -> ::std::result::Result<(), String> {
    result.map_err(|error| error.to_string())
}

fn shown(bytes: &[u8]) -> String {
    if bytes.len() <= 200 {
        bytes.escape_ascii().to_string()
    } else {
        ::std::format!("<{} bytes starting \"{}\">", bytes.len(), bytes[..48].escape_ascii())
    }
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\"; expected \"{}\"", shown(actual), shown(expected));
}

/// Sets one environment variable until dropped, then restores its previous state.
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
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        match self.previous.take() {
            Some(value) => unsafe { ::std::env::set_var(self.key, value) },
            None => unsafe { ::std::env::remove_var(self.key) },
        }
    }
}

/// The Writer::Filter of instantiate_current_writer for `command`, with SHELL=/bin/sh and FILE=`path`.
fn filter_writer(command: &str, path: &Path) -> Writer {
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let writer = instantiate_current_writer(Some(command), OsStr::new("-"), path.as_os_str(), true).unwrap();
    ::std::assert!(::std::matches!(writer, Writer::Filter(_)), "instantiate_current_writer with a filter");
    writer
}
'''
CASES = {
    'file_variant_flush_returns_ok_and_keeps_bytes_and_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-aa");
    let mut file = read_write(&path, b"abcdef");
    file.seek(SeekFrom::Start(2)).unwrap();
    let mut writer = Writer::File(file);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"abcdef", "file bytes after the flush");
    ::std::assert_eq!(file_of(&mut writer).stream_position().unwrap(), 2, "offset after the flush");
    file_of(&mut writer).write_all(b"XY").unwrap();
    assert_bytes(&::std::fs::read(&path).unwrap(), b"abXYef", "file bytes after writing at the kept offset");
    ''',
    'file_variant_flush_of_a_read_only_handle_returns_ok': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ab");
    ::std::fs::write(&path, b"read only bytes").unwrap();
    let mut writer = Writer::File(File::open(&path).unwrap());
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result on a read-only handle");
    let mut text = Vec::new();
    file_of(&mut writer).read_to_end(&mut text).unwrap();
    assert_bytes(&text, b"read only bytes", "bytes read through the handle after the flush");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"read only bytes", "file bytes after the flush");
    ''',
    'file_variant_flush_of_device_handles_returns_ok': r'''
    let mut full = Writer::File(OpenOptions::new().write(true).open("/dev/full").unwrap());
    let mut null = Writer::File(OpenOptions::new().write(true).open("/dev/null").unwrap());
    let full_result = full.flush();
    let null_result = null.flush();
    ::std::assert_eq!(flushed(full_result), Ok(()), "/dev/full flush result");
    ::std::assert_eq!(flushed(null_result), Ok(()), "/dev/null flush result");
    let after = file_of(&mut full).write(b"x").map_err(|error| error.raw_os_error());
    ::std::assert_eq!(after, Err(Some(libc::ENOSPC)), "write to /dev/full after the flush");
    ''',
    'file_variant_flush_sends_nothing_down_a_pipe': r'''
    let (mut reader, file) = page_pipe();
    let mut writer = Writer::File(file);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result on a pipe");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"", "bytes on the pipe after the flush");
    ::std::assert!(!closed, "pipe still open after the flush");
    ''',
    'file_variant_flush_with_a_closed_pipe_reader_returns_ok': r'''
    let (reader, file) = page_pipe();
    let mut writer = Writer::File(file);
    ::std::mem::drop(reader);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result without a reader");
    let after = file_of(&mut writer).write(b"x").map_err(|error| error.raw_os_error());
    ::std::assert_eq!(after, Err(Some(libc::EPIPE)), "write without a reader after the flush");
    ''',
    'file_variant_flush_with_a_full_pipe_returns_ok_and_keeps_its_bytes': r'''
    let (mut reader, mut file) = page_pipe();
    let queued = file.write(&[b'q'; PAGE]).map_err(|error| error.to_string());
    let mut writer = Writer::File(file);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result on the full pipe");
    ::std::assert_eq!(queued, Ok(PAGE), "bytes queued before the flush");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &[b'q'; PAGE], "bytes on the pipe after the flush");
    ::std::assert!(!closed, "pipe still open after the flush");
    ''',
    'file_variant_repeated_flushes_keep_the_descriptor_flags_length_and_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ac");
    ::std::fs::write(&path, b"appended").unwrap();
    let file = OpenOptions::new().append(true).open(&path).unwrap();
    let fd = file.as_raw_fd();
    let status_before = fd_flags(fd, libc::F_GETFL);
    let descriptor_before = fd_flags(fd, libc::F_GETFD);
    let mut writer = Writer::File(file);
    let first = writer.flush();
    let second = writer.flush();
    let third = writer.flush();
    ::std::assert_eq!([flushed(first), flushed(second), flushed(third)], [Ok(()), Ok(()), Ok(())],
        "results of three flushes");
    ::std::assert_eq!(file_of(&mut writer).as_raw_fd(), fd, "descriptor after the flushes");
    ::std::assert_eq!(fd_flags(fd, libc::F_GETFL), status_before, "status flags after the flushes");
    ::std::assert_eq!(fd_flags(fd, libc::F_GETFD), descriptor_before, "descriptor flags after the flushes");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 8, "file length after the flushes");
    ::std::assert_eq!(file_of(&mut writer).stream_position().unwrap(), 0, "offset after the flushes");
    ''',
    'filter_variant_flush_returns_ok_and_the_shell_process_keeps_receiving': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ad");
    let mut writer = filter_writer("cat > \"$FILE\"", &path);
    let first = writer.flush();
    let sent_first = writer.write(b"before|").map_err(|error| error.to_string());
    let second = writer.flush();
    let sent_second = writer.write(b"after").map_err(|error| error.to_string());
    let third = writer.flush();
    ::std::mem::drop(writer);
    ::std::assert_eq!([flushed(first), flushed(second), flushed(third)], [Ok(()), Ok(()), Ok(())],
        "results of three flushes");
    ::std::assert_eq!([sent_first, sent_second], [Ok(7), Ok(5)], "results of the writes between the flushes");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"before|after", "bytes the shell process wrote");
    ''',
    'filter_variant_flush_with_nothing_written_leaves_the_output_empty': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ae");
    let mut writer = filter_writer("cat > \"$FILE\"", &path);
    let result = writer.flush();
    ::std::mem::drop(writer);
    ::std::assert_eq!(flushed(result), Ok(()), "flush result");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"", "bytes the shell process wrote");
    ''',
}
