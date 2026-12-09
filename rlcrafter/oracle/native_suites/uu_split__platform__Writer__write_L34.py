"""Supplemental cases for uu_split::platform::Writer::write."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/mod.rs'
START = 774
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, PipeReader, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, OwnedFd, RawFd};
use ::std::path::Path;
use ::uucore::libc;

const PAGE: usize = 4096;

fn set_nonblocking(fd: RawFd) {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL on descriptor {fd}");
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

fn offset(writer: &mut Writer) -> u64 {
    file_of(writer).stream_position().unwrap()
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

fn counted(result: ::std::io::Result<usize>, label: &str) -> usize {
    match result {
        Ok(count) => count,
        Err(error) => ::std::panic!("{label}: returned the error {error}"),
    }
}

fn assert_os_error(result: ::std::io::Result<usize>, errno: i32, text: &str, label: &str) -> ::std::io::Error {
    let error = match result {
        Ok(count) => ::std::panic!("{label}: returned Ok({count})"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(errno), "{label}: raw OS error");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
    error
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
    'file_variant_writes_at_the_current_offset_and_returns_the_count': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-aa");
    let mut file = read_write(&path, b"0123456789");
    file.seek(SeekFrom::Start(3)).unwrap();
    let mut writer = Writer::File(file);
    let result = writer.write(b"abc");
    ::std::assert_eq!(counted(result, "write at offset 3"), 3, "write at offset 3: returned count");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"012abc6789", "file bytes");
    ::std::assert_eq!(offset(&mut writer), 6, "offset after the write");
    ''',
    'file_variant_successive_writes_advance_in_order': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ab");
    let mut writer = Writer::File(File::create(&path).unwrap());
    let every: Vec<u8> = (0..=255u8).collect();
    let pieces: [&[u8]; 4] = [b"first\n", &every, b"", b"last"];
    let mut expected = Vec::new();
    for (index, piece) in pieces.iter().enumerate() {
        let result = writer.write(piece);
        let label = ::std::format!("write {index} of {} bytes", piece.len());
        ::std::assert_eq!(counted(result, &label), piece.len(), "{label}: returned count");
        expected.extend_from_slice(piece);
        ::std::assert_eq!(offset(&mut writer), expected.len() as u64, "{label}: offset");
    }
    assert_bytes(&::std::fs::read(&path).unwrap(), &expected, "file bytes");
    ''',
    'file_variant_empty_buffer_returns_zero_and_changes_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ac");
    let mut file = read_write(&path, b"keep");
    file.seek(SeekFrom::Start(2)).unwrap();
    let mut writer = Writer::File(file);
    let result = writer.write(b"");
    ::std::assert_eq!(counted(result, "empty write"), 0, "empty write: returned count");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"keep", "file bytes");
    ::std::assert_eq!(offset(&mut writer), 2, "offset after the empty write");
    ''',
    'file_variant_writing_past_the_end_leaves_a_zero_filled_gap': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ad");
    let mut file = read_write(&path, b"abc");
    file.seek(SeekFrom::Start(6)).unwrap();
    let mut writer = Writer::File(file);
    let result = writer.write(b"Z");
    ::std::assert_eq!(counted(result, "write at offset 6 of a 3-byte file"), 1,
        "write at offset 6 of a 3-byte file: returned count");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"abc\0\0\0Z", "file bytes");
    ::std::assert_eq!(offset(&mut writer), 7, "offset after the write");
    ''',
    'file_variant_append_handle_writes_at_the_end': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ae");
    ::std::fs::write(&path, b"head").unwrap();
    let mut file = OpenOptions::new().append(true).open(&path).unwrap();
    file.seek(SeekFrom::Start(0)).unwrap();
    let mut writer = Writer::File(file);
    let first = writer.write(b"-tail");
    ::std::assert_eq!(counted(first, "first append write"), 5, "first append write: returned count");
    ::std::assert_eq!(counted(writer.write(b"+more"), "second append write"), 5, "second append write: returned count");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"head-tail+more", "file bytes");
    ''',
    'file_variant_read_only_handle_returns_bad_file_descriptor': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-af");
    ::std::fs::write(&path, b"read only").unwrap();
    let mut writer = Writer::File(File::open(&path).unwrap());
    let result = writer.write(b"x");
    assert_os_error(result, libc::EBADF, "Bad file descriptor (os error 9)", "one byte on a read-only handle");
    assert_os_error(writer.write(b""), libc::EBADF, "Bad file descriptor (os error 9)",
        "empty write on a read-only handle");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"read only", "file bytes");
    ''',
    'file_variant_device_results_are_returned_unchanged': r'''
    let mut full = Writer::File(OpenOptions::new().write(true).open("/dev/full").unwrap());
    let result = full.write(b"x");
    let error = assert_os_error(result, libc::ENOSPC, "No space left on device (os error 28)", "one byte to /dev/full");
    ::std::assert_eq!(error.kind(), ErrorKind::StorageFull, "one byte to /dev/full: error kind");
    assert_os_error(full.write(b""), libc::ENOSPC, "No space left on device (os error 28)", "empty write to /dev/full");
    let mut null = Writer::File(OpenOptions::new().write(true).open("/dev/null").unwrap());
    let large = ::std::vec![b'n'; 1 << 20];
    ::std::assert_eq!(counted(null.write(&large), "1 MiB to /dev/null"), 1 << 20, "1 MiB to /dev/null: returned count");
    ::std::assert_eq!(counted(null.write(b""), "empty write to /dev/null"), 0, "empty write to /dev/null: returned count");
    ''',
    'file_variant_makes_one_write_call_on_a_nonblocking_pipe': r'''
    let (mut reader, file) = page_pipe();
    let mut writer = Writer::File(file);
    let data: Vec<u8> = (0..10_000u32).map(|index| (index * 7 % 251) as u8).collect();
    let first = writer.write(&data);
    ::std::assert_eq!(counted(first, "10000 bytes into an empty one-page pipe"), PAGE,
        "10000 bytes into an empty one-page pipe: returned count");
    let error = assert_os_error(writer.write(b"more"), libc::EAGAIN, "Resource temporarily unavailable (os error 11)",
        "four bytes into the full pipe");
    ::std::assert_eq!(error.kind(), ErrorKind::WouldBlock, "four bytes into the full pipe: error kind");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &data[..PAGE], "bytes on the pipe");
    ::std::assert!(!closed, "pipe still open after the writes");
    ::std::assert_eq!(counted(writer.write(b"more"), "four bytes after draining"), 4,
        "four bytes after draining: returned count");
    let (bytes, _) = drain(&mut reader);
    assert_bytes(&bytes, b"more", "bytes on the pipe after draining");
    ''',
    'file_variant_pipe_without_reader_returns_broken_pipe': r'''
    let (reader, file) = page_pipe();
    let mut writer = Writer::File(file);
    ::std::mem::drop(reader);
    let result = writer.write(b"lost");
    let error = assert_os_error(result, libc::EPIPE, "Broken pipe (os error 32)", "write without a reader");
    ::std::assert_eq!(error.kind(), ErrorKind::BrokenPipe, "write without a reader: error kind");
    ::std::assert_eq!(counted(writer.write(b""), "empty write without a reader"), 0,
        "empty write without a reader: returned count");
    ''',
    'file_variant_large_buffer_is_written_whole_to_a_regular_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ag");
    let mut writer = Writer::File(File::create(&path).unwrap());
    let data: Vec<u8> = (0..(3u32 << 20)).map(|index| (index % 241) as u8).collect();
    let result = writer.write(&data);
    ::std::assert_eq!(counted(result, "3 MiB write"), data.len(), "3 MiB write: returned count");
    ::std::assert_eq!(offset(&mut writer), data.len() as u64, "offset after the write");
    assert_bytes(&::std::fs::read(&path).unwrap(), &data, "file bytes");
    ''',
    'filter_variant_sends_every_write_to_the_shell_process': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-aa");
    let mut writer = filter_writer("cat > \"$FILE\"", &path);
    let every: Vec<u8> = (0..=255u8).collect();
    let pieces: [&[u8]; 3] = [b"filter\n", b"", &every];
    let mut expected = Vec::new();
    for (index, piece) in pieces.iter().enumerate() {
        let result = writer.write(piece);
        let label = ::std::format!("write {index} of {} bytes", piece.len());
        ::std::assert_eq!(counted(result, &label), piece.len(), "{label}: returned count");
        expected.extend_from_slice(piece);
    }
    ::std::mem::drop(writer);
    assert_bytes(&::std::fs::read(&path).unwrap(), &expected, "bytes the shell process wrote");
    ''',
    'filter_variant_one_large_write_is_complete': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ab");
    let mut writer = filter_writer("cat > \"$FILE\"", &path);
    let data: Vec<u8> = (0..200_000u32).map(|index| (index % 253) as u8).collect();
    let result = writer.write(&data);
    ::std::assert_eq!(counted(result, "200000-byte write"), data.len(), "200000-byte write: returned count");
    ::std::mem::drop(writer);
    assert_bytes(&::std::fs::read(&path).unwrap(), &data, "bytes the shell process wrote");
    ''',
}
