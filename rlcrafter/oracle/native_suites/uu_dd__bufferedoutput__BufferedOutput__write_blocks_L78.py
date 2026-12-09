"""Supplemental cases for uu_dd::bufferedoutput::BufferedOutput::write_blocks."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/bufferedoutput.rs'
START = 2446
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::{Density, Dest, Settings};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek};
use ::std::os::fd::{AsRawFd, OwnedFd};
use ::std::path::{Path, PathBuf};

fn obs_settings(obs: usize) -> Settings {
    Settings { obs, ..Default::default() }
}

/// A buffered output over `dst` holding `pending` bytes.
fn buffered<'a>(dst: Dest, settings: &'a Settings, pending: &[u8]) -> BufferedOutput<'a> {
    BufferedOutput { inner: Output { dst, settings }, buf: pending.to_vec() }
}

/// The (complete, partial, bytes) counts of a successful call.
fn written(result: ::std::io::Result<WriteStat>, label: &str) -> (u64, u64, u128) {
    match result {
        Ok(stat) => (stat.writes_complete, stat.writes_partial, stat.bytes_total),
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
}

fn failed(result: ::std::io::Result<WriteStat>, label: &str) -> ::std::io::Error {
    match result {
        Ok(stat) => ::std::panic!("{label}: returned Ok with counts {:?}",
            (stat.writes_complete, stat.writes_partial, stat.bytes_total)),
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

/// A read-only file holding `bytes`: writes to it fail with EBADF.
fn read_only_with(dir: &Path, name: &str, bytes: &[u8]) -> (PathBuf, File) {
    let path = dir.join(name);
    ::std::fs::write(&path, bytes).unwrap();
    let file = File::open(&path).unwrap();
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

/// One call on a fresh output over an empty read-write file: (counts, file bytes, held bytes, file offset).
fn one_call(dir: &Path, name: &str, obs: usize, pending: &[u8], input: &[u8]) -> ((u64, u64, u128), Vec<u8>, Vec<u8>, u64) {
    let settings = obs_settings(obs);
    let (path, file) = file_with(dir, name, b"");
    let mut probe = probe(&file);
    let mut output = buffered(Dest::File(file, Density::Dense), &settings, pending);
    let result = output.write_blocks(input);
    let label = ::std::format!("obs {obs}, {} held and {} new bytes", pending.len(), input.len());
    (written(result, &label), contents(&path), output.buf.clone(), offset(&mut probe))
}

/// Checks `one_call` rows: (obs, held bytes, new bytes, counts, bytes of held + new that reach the file).
fn check_rows(rows: &[(usize, &[u8], &[u8], (u64, u64, u128), usize)]) {
    let dir = ::tempfile::tempdir().unwrap();
    for (index, &(obs, pending, input, expected, count)) in rows.iter().enumerate() {
        let (counts, file_bytes, held, file_offset) = one_call(dir.path(), &::std::format!("output-{index}"), obs, pending, input);
        let label = ::std::format!("obs {obs}, held {}, new {}", shown(pending), shown(input));
        let all = [pending, input].concat();
        ::std::assert_eq!(counts, expected, "{label}: counts");
        assert_bytes(&file_bytes, &all[..count], &::std::format!("{label}: file bytes"));
        assert_bytes(&held, &all[count..], &::std::format!("{label}: held bytes"));
        ::std::assert_eq!(file_offset, count as u64, "{label}: file offset");
    }
}
'''
CASES = {
    'whole_blocks_reach_the_file_and_the_remainder_is_held': r'''
    let long = pattern(1100);
    check_rows(&[
        (4, b"", b"abcd", (1, 0, 4), 4),
        (4, b"", b"abcdefghij", (2, 0, 8), 8),
        (4, b"ab", b"cd", (1, 0, 4), 4),
        (4, b"abc", b"d", (1, 0, 4), 4),
        (4, b"abc", b"defghijk", (2, 0, 8), 8),
        (4, b"a", b"bcdefghijklmnop", (4, 0, 16), 16),
        (5, b"abcd", b"efghijklmnopq", (3, 0, 15), 15),
        (1, b"", b"xyz", (3, 0, 3), 3),
        (3, b"", b"abc", (1, 0, 3), 3),
        (3, b"ab", b"cdefghi", (3, 0, 9), 9),
        (512, &long[..100], &long[100..], (2, 0, 1024), 1024),
    ]);
    ''',
    'fewer_than_obs_bytes_are_held_without_writing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = read_only_with(dir.path(), "read-only", b"read-only bytes");
    let mut probe = probe(&file);
    let settings = obs_settings(8);
    let mut output = buffered(Dest::File(file, Density::Dense), &settings, b"");
    let steps: [(&[u8], &[u8]); 6] = [
        (b"", b""), (b"abc", b"abc"), (b"", b"abc"), (b"d", b"abcd"), (b"efg", b"abcdefg"), (b"", b"abcdefg"),
    ];
    for (input, held) in steps {
        let result = output.write_blocks(input);
        let label = ::std::format!("new {} with held {}", shown(input), shown(held));
        ::std::assert_eq!(written(result, &label), (0, 0, 0), "{label}: counts");
        assert_bytes(&output.buf, held, &::std::format!("{label}: held bytes"));
    }
    ::std::assert_eq!(contents(&path), b"read-only bytes", "file bytes");
    ::std::assert_eq!(offset(&mut probe), 0, "file offset");
    let result = output.write_blocks(b"h");
    let error = failed(result, "eighth byte at obs 8");
    assert_os_error(&error, ::libc::EBADF, "Bad file descriptor (os error 9)", "eighth byte at obs 8");
    assert_bytes(&output.buf, b"abcdefgh", "held bytes after the error");
    ''',
    'read_only_destination_error_holds_the_whole_blocks_and_drops_the_remainder': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (read_only_path, read_only) = read_only_with(dir.path(), "read-only", b"untouched");
    let settings = obs_settings(3);
    let mut output = buffered(Dest::File(read_only, Density::Dense), &settings, b"ab");
    let result = output.write_blocks(b"cdefg");
    let error = failed(result, "read-only file");
    assert_os_error(&error, ::libc::EBADF, "Bad file descriptor (os error 9)", "read-only file");
    assert_bytes(&output.buf, b"abcdef", "held bytes after the error");
    ::std::assert_eq!(contents(&read_only_path), b"untouched", "read-only file bytes");
    let (path, file) = file_with(dir.path(), "output", b"");
    output.inner.dst = Dest::File(file, Density::Dense);
    let result = output.write_blocks(b"");
    ::std::assert_eq!(written(result, "empty input with 6 held bytes"), (2, 0, 6), "empty input with 6 held bytes: counts");
    ::std::assert_eq!(contents(&path), b"abcdef", "read-write file bytes");
    assert_bytes(&output.buf, b"", "held bytes after the second call");
    ''',
    'full_device_error_holds_the_whole_blocks_and_drops_the_remainder': r'''
    let full = ::std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap();
    let settings = obs_settings(4);
    let mut output = buffered(Dest::File(full, Density::Dense), &settings, b"ab");
    let result = output.write_blocks(b"cdefghi");
    let error = failed(result, "/dev/full");
    ::std::assert_eq!(error.kind(), ErrorKind::StorageFull, "/dev/full: error kind");
    assert_os_error(&error, ::libc::ENOSPC, "No space left on device (os error 28)", "/dev/full");
    assert_bytes(&output.buf, b"abcdefgh", "held bytes after the error");
    ''',
    'held_bytes_of_one_block_or_more_are_written_whole': r'''
    check_rows(&[
        (3, b"abc", b"", (1, 0, 3), 3),
        (3, b"abcd", b"x", (1, 1, 4), 4),
        (3, b"abcde", b"x", (2, 0, 6), 6),
        (3, b"abcdefg", b"x", (2, 1, 7), 7),
        (3, b"abcdefg", b"xy", (3, 0, 9), 9),
        (2, b"abc", b"xyz", (3, 0, 6), 6),
        (4, b"abcdef", b"xyz", (2, 0, 8), 8),
        (4, b"abcdef", b"x", (1, 1, 6), 6),
        (4, b"abcdef", b"", (1, 1, 6), 6),
    ]);
    ''',
    'consecutive_calls_write_every_whole_block_of_the_stream': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let lengths = [0usize, 1, 5, 1, 6, 7, 8, 13, 14, 15, 0, 2, 20, 21, 3, 4, 49, 1, 16, 32, 17, 31];
    let data = pattern(lengths.iter().sum());
    for obs in [1usize, 2, 3, 7, 16] {
        let settings = obs_settings(obs);
        let (path, file) = file_with(dir.path(), &::std::format!("stream-{obs}"), b"");
        let mut output = buffered(Dest::File(file, Density::Dense), &settings, b"");
        let mut total = 0;
        let mut flushed = 0;
        for length in lengths {
            let result = output.write_blocks(&data[total..total + length]);
            let label = ::std::format!("obs {obs}, stream bytes {total}..{}", total + length);
            total += length;
            let whole = total / obs * obs;
            let count = whole - flushed;
            ::std::assert_eq!(written(result, &label), ((count / obs) as u64, 0, count as u128), "{label}: counts");
            flushed = whole;
            assert_bytes(&contents(&path), &data[..flushed], &::std::format!("{label}: file bytes"));
            assert_bytes(&output.buf, &data[flushed..total], &::std::format!("{label}: held bytes"));
        }
    }
    ''',
    'large_obs_collects_blocks_across_calls': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "output", b"");
    let mut probe = probe(&file);
    let data = pattern(20481);
    let settings = obs_settings(4096);
    let mut output = buffered(Dest::File(file, Density::Dense), &settings, b"");
    let steps: [(usize, (u64, u64, u128), usize); 5] = [
        (10000, (2, 0, 8192), 8192),
        (2288, (1, 0, 4096), 12288),
        (4095, (0, 0, 0), 12288),
        (1, (1, 0, 4096), 16384),
        (4097, (1, 0, 4096), 20480),
    ];
    let mut total = 0;
    for (length, expected, flushed) in steps {
        let result = output.write_blocks(&data[total..total + length]);
        let label = ::std::format!("stream bytes {total}..{}", total + length);
        total += length;
        ::std::assert_eq!(written(result, &label), expected, "{label}: counts");
        assert_bytes(&contents(&path), &data[..flushed], &::std::format!("{label}: file bytes"));
        assert_bytes(&output.buf, &data[flushed..total], &::std::format!("{label}: held bytes"));
        ::std::assert_eq!(offset(&mut probe), flushed as u64, "{label}: file offset");
    }
    ''',
    'short_writes_count_as_partial_and_their_unwritten_bytes_are_not_held': r'''
    let (mut reader, writer) = one_page_pipe();
    let data = pattern(10000);
    let settings = obs_settings(5000);
    let mut output = buffered(Dest::Fifo(writer), &settings, b"");
    let result = output.write_blocks(&data[..5003]);
    ::std::assert_eq!(written(result, "5003 bytes at obs 5000 into a one-page pipe"), (0, 1, 4096),
        "5003 bytes at obs 5000 into a one-page pipe: counts");
    assert_bytes(&output.buf, &data[5000..5003], "held bytes after the short write");
    let result = output.write_blocks(&data[5003..]);
    let error = failed(result, "4997 more bytes into the full pipe");
    ::std::assert_eq!(error.kind(), ErrorKind::WouldBlock, "4997 more bytes into the full pipe: error kind");
    assert_os_error(&error, ::libc::EAGAIN, "Resource temporarily unavailable (os error 11)",
        "4997 more bytes into the full pipe");
    assert_bytes(&output.buf, &data[5000..], "held bytes after the error");
    assert_bytes(&take(&mut reader), &data[..4096], "pipe bytes after the error");
    let result = output.write_blocks(b"");
    ::std::assert_eq!(written(result, "empty input with 5000 held bytes"), (0, 1, 4096),
        "empty input with 5000 held bytes: counts");
    assert_bytes(&output.buf, b"", "held bytes after the second short write");
    assert_bytes(&take(&mut reader), &data[5000..9096], "pipe bytes after the second short write");
    ''',
    'sparse_zero_blocks_of_held_and_new_bytes_are_skipped_by_seeking': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "sparse", b"");
    let mut probe = probe(&file);
    let settings = obs_settings(4);
    let mut output = buffered(Dest::File(file, Density::Sparse), &settings, b"\0\0");
    let result = output.write_blocks(b"\0\0ab\0\0\0\0\0");
    ::std::assert_eq!(written(result, "two held zeros and 9 new bytes"), (2, 0, 8), "two held zeros and 9 new bytes: counts");
    assert_bytes(&output.buf, b"\0\0\0", "held bytes after the first call");
    ::std::assert_eq!(length(&path), 8, "file length after the first call");
    ::std::assert_eq!(contents(&path), b"\0\0\0\0ab\0\0", "file bytes after the first call");
    ::std::assert_eq!(offset(&mut probe), 8, "file offset after the first call");
    let result = output.write_blocks(b"\0");
    ::std::assert_eq!(written(result, "three held zeros and one new zero"), (1, 0, 4),
        "three held zeros and one new zero: counts");
    assert_bytes(&output.buf, b"", "held bytes after the second call");
    ::std::assert_eq!(length(&path), 8, "file length after the second call");
    ::std::assert_eq!(offset(&mut probe), 12, "file offset after the second call");
    ''',
    'fifo_and_stdout_destinations_receive_whole_blocks': r'''
    let (mut reader, writer) = one_page_pipe();
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "stdout", b"");
    let fifo_settings = obs_settings(3);
    let stdout_settings = obs_settings(2);
    let mut fifo = buffered(Dest::Fifo(writer), &fifo_settings, b"");
    let mut stdout = buffered(Dest::Stdout(file), &stdout_settings, b"");
    let fifo_result = fifo.write_blocks(b"ab");
    let stdout_result = stdout.write_blocks(b"xyz");
    ::std::assert_eq!(written(fifo_result, "fifo, 2 bytes at obs 3"), (0, 0, 0), "fifo, 2 bytes at obs 3: counts");
    assert_bytes(&take(&mut reader), b"", "fifo, 2 bytes at obs 3: pipe bytes");
    assert_bytes(&fifo.buf, b"ab", "fifo, 2 bytes at obs 3: held bytes");
    ::std::assert_eq!(written(stdout_result, "stdout, 3 bytes at obs 2"), (1, 0, 2), "stdout, 3 bytes at obs 2: counts");
    ::std::assert_eq!(contents(&path), b"xy", "stdout, 3 bytes at obs 2: file bytes");
    assert_bytes(&stdout.buf, b"z", "stdout, 3 bytes at obs 2: held bytes");
    let result = fifo.write_blocks(b"cdefgh");
    ::std::assert_eq!(written(result, "fifo, 6 more bytes"), (2, 0, 6), "fifo, 6 more bytes: counts");
    assert_bytes(&take(&mut reader), b"abcdef", "fifo, 6 more bytes: pipe bytes");
    assert_bytes(&fifo.buf, b"gh", "fifo, 6 more bytes: held bytes");
    ''',
}
