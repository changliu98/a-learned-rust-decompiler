"""Supplemental cases for uu_dd::bufferedoutput::BufferedOutput::flush."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/bufferedoutput.rs'
START = 1730
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::{Density, Dest, Settings};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom};
use ::std::os::fd::{AsRawFd, OwnedFd};
use ::std::path::{Path, PathBuf};

fn obs_settings(obs: usize) -> Settings {
    Settings { obs, ..Default::default() }
}

/// A buffered output over `dst` holding `pending` bytes.
fn buffered<'a>(dst: Dest, settings: &'a Settings, pending: &[u8]) -> BufferedOutput<'a> {
    BufferedOutput { inner: Output { dst, settings }, buf: pending.to_vec() }
}

fn counts(stat: &WriteStat) -> (u64, u64, u128) {
    (stat.writes_complete, stat.writes_partial, stat.bytes_total)
}

/// The (complete, partial, bytes) counts of a successful flush.
fn flushed(result: ::std::io::Result<WriteStat>, label: &str) -> (u64, u64, u128) {
    match result {
        Ok(stat) => counts(&stat),
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
}

fn failed(result: ::std::io::Result<WriteStat>, label: &str) -> ::std::io::Error {
    match result {
        Ok(stat) => ::std::panic!("{label}: returned Ok with counts {:?}", counts(&stat)),
        Err(error) => error,
    }
}

fn assert_os_error(error: &::std::io::Error, code: i32, text: &str, label: &str) {
    ::std::assert_eq!(error.raw_os_error(), Some(code), "{label}: raw OS error");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

/// `len` bytes; byte `i` is the top byte of the 32-bit product `i * 0x9E3779B1`.
fn pattern(len: usize) -> Vec<u8> {
    (0..len).map(|index| ((index as u32).wrapping_mul(0x9E37_79B1) >> 24) as u8).collect()
}

/// Up to 40 bytes escaped, with the length when there are more.
fn shown(bytes: &[u8]) -> String {
    let head: String = bytes.iter().take(40).flat_map(|&byte| ::std::ascii::escape_default(byte)).map(char::from).collect();
    if bytes.len() <= 40 {
        ::std::format!("b\"{head}\"")
    } else {
        ::std::format!("<{} bytes starting b\"{head}\">", bytes.len())
    }
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    if actual != expected {
        let index = actual.iter().zip(expected).position(|(left, right)| left != right)
            .unwrap_or(actual.len().min(expected.len()));
        let from = index.saturating_sub(8);
        ::std::panic!("{label}: {} bytes, expected {}; first difference at index {index}: {} against {}",
            actual.len(), expected.len(), shown(&actual[from..]), shown(&expected[from..]));
    }
}

/// A read-write file holding `bytes`.
fn file_with(dir: &Path, name: &str, bytes: &[u8]) -> (PathBuf, File) {
    let path = dir.join(name);
    ::std::fs::write(&path, bytes).unwrap();
    let file = ::std::fs::OpenOptions::new().read(true).write(true).open(&path).unwrap();
    (path, file)
}

/// A second descriptor sharing the file's offset.
fn probe(file: &File) -> File {
    file.try_clone().unwrap()
}

fn offset(probe: &mut File) -> u64 {
    probe.stream_position().unwrap()
}

fn contents(path: &Path) -> Vec<u8> {
    ::std::fs::read(path).unwrap()
}

fn length(path: &Path) -> u64 {
    ::std::fs::metadata(path).unwrap().len()
}

/// A pipe of one 4096-byte page as (read end, write end), both non-blocking.
fn one_page_pipe() -> (File, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let reader = File::from(OwnedFd::from(reader));
    let writer = File::from(OwnedFd::from(writer));
    ::std::assert_eq!(unsafe { ::libc::fcntl(writer.as_raw_fd(), ::libc::F_SETPIPE_SZ, 4096) }, 4096, "F_SETPIPE_SZ");
    for end in [&reader, &writer] {
        let flags = unsafe { ::libc::fcntl(end.as_raw_fd(), ::libc::F_GETFL) };
        ::std::assert!(flags >= 0, "F_GETFL");
        ::std::assert_eq!(unsafe { ::libc::fcntl(end.as_raw_fd(), ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0,
            "F_SETFL O_NONBLOCK");
    }
    (reader, writer)
}

/// The bytes the pipe holds now; its write end stays open.
fn take(reader: &mut File) -> Vec<u8> {
    let mut bytes = Vec::new();
    let mut chunk = [0u8; 1024];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => ::std::panic!("the pipe reported end-of-file after {} bytes", bytes.len()),
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => return bytes,
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
}
'''
CASES = {
    'pending_bytes_reach_the_file_in_obs_chunks': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let long = pattern(1000);
    let rows: [(usize, &[u8], (u64, u64, u128)); 13] = [
        (4, b"a", (0, 1, 1)),
        (4, b"abc", (0, 1, 3)),
        (4, b"abcd", (1, 0, 4)),
        (4, b"abcde", (1, 1, 5)),
        (4, b"abcdefgh", (2, 0, 8)),
        (4, b"abcdefghi", (2, 1, 9)),
        (1, b"xyz", (3, 0, 3)),
        (2, b"xyz", (1, 1, 3)),
        (3, b"xyz", (1, 0, 3)),
        (7, &long, (142, 1, 1000)),
        (999, &long, (1, 1, 1000)),
        (1000, &long, (1, 0, 1000)),
        (1001, &long, (0, 1, 1000)),
    ];
    for (index, (obs, pending, expected)) in rows.iter().enumerate() {
        let settings = obs_settings(*obs);
        let (path, file) = file_with(dir.path(), &::std::format!("output-{index}"), b"");
        let mut probe = probe(&file);
        let mut output = buffered(Dest::File(file, Density::Dense), &settings, pending);
        let result = output.flush();
        let label = ::std::format!("obs {obs}, {} held bytes", pending.len());
        ::std::assert_eq!(flushed(result, &label), *expected, "{label}: counts");
        assert_bytes(&contents(&path), pending, &::std::format!("{label}: file bytes"));
        assert_bytes(&output.buf, b"", &::std::format!("{label}: held bytes after flush"));
        ::std::assert_eq!(offset(&mut probe), pending.len() as u64, "{label}: file offset");
    }
    ''',
    'empty_buffer_writes_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, mut file) = file_with(dir.path(), "output", b"0123456789");
    file.seek(SeekFrom::Start(4)).unwrap();
    let mut file_probe = probe(&file);
    let read_only_path = dir.path().join("read-only");
    ::std::fs::write(&read_only_path, b"read-only bytes").unwrap();
    let read_only = File::open(&read_only_path).unwrap();
    let mut read_only_probe = probe(&read_only);
    let settings = obs_settings(4);
    let mut writable = buffered(Dest::File(file, Density::Dense), &settings, b"");
    let mut unwritable = buffered(Dest::File(read_only, Density::Dense), &settings, b"");
    let mut sink = buffered(Dest::Sink, &settings, b"");
    let writable_result = writable.flush();
    let unwritable_result = unwritable.flush();
    let sink_result = sink.flush();
    ::std::assert_eq!(flushed(writable_result, "read-write file"), (0, 0, 0), "read-write file: counts");
    ::std::assert_eq!(flushed(unwritable_result, "read-only file"), (0, 0, 0), "read-only file: counts");
    ::std::assert_eq!(flushed(sink_result, "sink"), (0, 0, 0), "sink: counts");
    ::std::assert_eq!(contents(&path), b"0123456789", "read-write file bytes");
    ::std::assert_eq!(offset(&mut file_probe), 4, "read-write file offset");
    ::std::assert_eq!(contents(&read_only_path), b"read-only bytes", "read-only file bytes");
    ::std::assert_eq!(offset(&mut read_only_probe), 0, "read-only file offset");
    for (label, output) in [("read-write file", &writable), ("read-only file", &unwritable), ("sink", &sink)] {
        assert_bytes(&output.buf, b"", &::std::format!("{label}: held bytes after flush"));
    }
    ''',
    'bytes_are_written_at_the_current_file_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, mut file) = file_with(dir.path(), "output", b"0123456789");
    file.seek(SeekFrom::Start(3)).unwrap();
    let mut probe = probe(&file);
    let settings = obs_settings(8);
    let mut output = buffered(Dest::File(file, Density::Dense), &settings, b"abc");
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "3 held bytes at offset 3"), (0, 1, 3), "counts");
    ::std::assert_eq!(contents(&path), b"012abc6789", "file bytes");
    ::std::assert_eq!(offset(&mut probe), 6, "file offset");
    assert_bytes(&output.buf, b"", "held bytes after flush");
    ''',
    'flush_then_write_blocks_then_flush_writes_each_byte_once': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "output", b"");
    let mut probe = probe(&file);
    let settings = obs_settings(4);
    let mut output = buffered(Dest::File(file, Density::Dense), &settings, b"ab");
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "first flush"), (0, 1, 2), "first flush: counts");
    ::std::assert_eq!(contents(&path), b"ab", "file bytes after the first flush");
    assert_bytes(&output.buf, b"", "held bytes after the first flush");
    let stat = output.write_blocks(b"cdefgh").unwrap();
    ::std::assert_eq!(counts(&stat), (1, 0, 4), "write_blocks of 6 bytes: counts");
    ::std::assert_eq!(contents(&path), b"abcdef", "file bytes after write_blocks");
    assert_bytes(&output.buf, b"gh", "held bytes after write_blocks");
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "second flush"), (0, 1, 2), "second flush: counts");
    ::std::assert_eq!(contents(&path), b"abcdefgh", "file bytes after the second flush");
    assert_bytes(&output.buf, b"", "held bytes after the second flush");
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "third flush"), (0, 0, 0), "third flush: counts");
    ::std::assert_eq!(contents(&path), b"abcdefgh", "file bytes after the third flush");
    ::std::assert_eq!(offset(&mut probe), 8, "file offset after the third flush");
    ''',
    'read_only_destination_error_keeps_every_held_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let read_only_path = dir.path().join("read-only");
    ::std::fs::write(&read_only_path, b"original").unwrap();
    let read_only = File::open(&read_only_path).unwrap();
    let settings = obs_settings(4);
    let mut output = buffered(Dest::File(read_only, Density::Dense), &settings, b"abcdef");
    let result = output.flush();
    let error = failed(result, "read-only file");
    assert_os_error(&error, ::libc::EBADF, "Bad file descriptor (os error 9)", "read-only file");
    assert_bytes(&output.buf, b"abcdef", "held bytes after the error");
    ::std::assert_eq!(contents(&read_only_path), b"original", "read-only file bytes");
    let (path, file) = file_with(dir.path(), "output", b"");
    output.inner.dst = Dest::File(file, Density::Dense);
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "flush to a read-write file"), (1, 1, 6), "flush to a read-write file: counts");
    ::std::assert_eq!(contents(&path), b"abcdef", "read-write file bytes");
    assert_bytes(&output.buf, b"", "held bytes after the second flush");
    ''',
    'full_device_error_keeps_every_held_byte': r'''
    let full = ::std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap();
    let settings = obs_settings(3);
    let mut output = buffered(Dest::File(full, Density::Dense), &settings, b"abcdefg");
    let result = output.flush();
    let error = failed(result, "/dev/full");
    ::std::assert_eq!(error.kind(), ErrorKind::StorageFull, "/dev/full: error kind");
    assert_os_error(&error, ::libc::ENOSPC, "No space left on device (os error 28)", "/dev/full");
    assert_bytes(&output.buf, b"abcdefg", "held bytes after the error");
    ''',
    'short_write_drains_only_the_written_prefix': r'''
    let (mut reader, writer) = one_page_pipe();
    let data = pattern(5000);
    let settings = obs_settings(8192);
    let mut output = buffered(Dest::Fifo(writer), &settings, &data);
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "5000 held bytes into a one-page pipe"), (0, 1, 4096),
        "5000 held bytes into a one-page pipe: counts");
    assert_bytes(&output.buf, &data[4096..], "held bytes after the short write");
    assert_bytes(&take(&mut reader), &data[..4096], "pipe bytes after the short write");
    let result = output.flush();
    ::std::assert_eq!(flushed(result, "904 held bytes into an empty pipe"), (0, 1, 904),
        "904 held bytes into an empty pipe: counts");
    assert_bytes(&output.buf, b"", "held bytes after the second flush");
    assert_bytes(&take(&mut reader), &data[4096..], "pipe bytes after the second flush");
    ''',
    'error_after_a_short_first_chunk_keeps_every_held_byte': r'''
    let (mut reader, writer) = one_page_pipe();
    let data = pattern(6000);
    let settings = obs_settings(5000);
    let mut output = buffered(Dest::Fifo(writer), &settings, &data);
    let result = output.flush();
    let error = failed(result, "6000 held bytes at obs 5000 into a one-page pipe");
    ::std::assert_eq!(error.kind(), ErrorKind::WouldBlock, "error kind");
    assert_os_error(&error, ::libc::EAGAIN, "Resource temporarily unavailable (os error 11)",
        "6000 held bytes at obs 5000 into a one-page pipe");
    assert_bytes(&output.buf, &data, "held bytes after the error");
    assert_bytes(&take(&mut reader), &data[..4096], "pipe bytes after the error");
    ''',
    'sparse_file_seeks_over_zero_chunks': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (inner_path, inner_file) = file_with(dir.path(), "zero-chunk-inside", b"");
    let (tail_path, tail_file) = file_with(dir.path(), "zero-chunk-last", b"");
    let mut inner_probe = probe(&inner_file);
    let mut tail_probe = probe(&tail_file);
    let settings = obs_settings(4);
    let mut inner = buffered(Dest::File(inner_file, Density::Sparse), &settings, b"ab\0\0\0\0\0\0cd\0");
    let mut tail = buffered(Dest::File(tail_file, Density::Sparse), &settings, b"xy\0\0\0\0\0");
    let inner_result = inner.flush();
    let tail_result = tail.flush();
    ::std::assert_eq!(flushed(inner_result, "zero chunk inside"), (2, 1, 11), "zero chunk inside: counts");
    ::std::assert_eq!(contents(&inner_path), b"ab\0\0\0\0\0\0cd\0", "zero chunk inside: file bytes");
    ::std::assert_eq!(offset(&mut inner_probe), 11, "zero chunk inside: file offset");
    ::std::assert_eq!(flushed(tail_result, "zero chunk last"), (1, 1, 7), "zero chunk last: counts");
    ::std::assert_eq!(length(&tail_path), 4, "zero chunk last: file length");
    ::std::assert_eq!(contents(&tail_path), b"xy\0\0", "zero chunk last: file bytes");
    ::std::assert_eq!(offset(&mut tail_probe), 7, "zero chunk last: file offset");
    assert_bytes(&inner.buf, b"", "zero chunk inside: held bytes after flush");
    assert_bytes(&tail.buf, b"", "zero chunk last: held bytes after flush");
    ''',
    'fifo_and_stdout_destinations_receive_the_held_bytes': r'''
    let (mut reader, writer) = one_page_pipe();
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "stdout", b"");
    let fifo_settings = obs_settings(3);
    let stdout_settings = obs_settings(2);
    let mut fifo = buffered(Dest::Fifo(writer), &fifo_settings, b"abcdefg");
    let mut stdout = buffered(Dest::Stdout(file), &stdout_settings, b"xyz");
    let fifo_result = fifo.flush();
    let stdout_result = stdout.flush();
    ::std::assert_eq!(flushed(fifo_result, "fifo"), (2, 1, 7), "fifo: counts");
    assert_bytes(&take(&mut reader), b"abcdefg", "fifo: pipe bytes");
    assert_bytes(&fifo.buf, b"", "fifo: held bytes after flush");
    ::std::assert_eq!(flushed(stdout_result, "stdout"), (1, 1, 3), "stdout: counts");
    ::std::assert_eq!(contents(&path), b"xyz", "stdout: file bytes");
    assert_bytes(&stdout.buf, b"", "stdout: held bytes after flush");
    ''',
}
