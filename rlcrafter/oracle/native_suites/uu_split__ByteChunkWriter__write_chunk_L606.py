"""Supplemental cases for uu_split::ByteChunkWriter::write_chunk."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 23457
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsString;
use ::std::fs::File;
use ::std::io::{ErrorKind, Read};
use ::std::os::fd::{AsRawFd, OwnedFd};
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

/// Settings parsed from `split DIR/input DIR/part-`.
fn settings_in(dir: &Path) -> Settings {
    let matches = uu_app().try_get_matches_from([
        OsString::from("split"),
        dir.join("input").into_os_string(),
        dir.join("part-").into_os_string(),
    ]).unwrap();
    Settings::from(&matches, None).unwrap()
}

fn part(dir: &Path, suffix: &str) -> OsString {
    dir.join(::std::format!("part-{suffix}")).into_os_string()
}

/// The stderr line naming the chunk shown as `shown` with the error text `text`.
fn line(shown: &str, text: &str) -> Vec<u8> {
    ::std::format!("{}: {}: {}\n", ::uucore::util_name(), shown, text).into_bytes()
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\" != \"{}\"", actual.escape_ascii(), expected.escape_ascii());
}

fn assert_empty_other(error: &::std::io::Error, label: &str) {
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), "", "{label}: error text");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert_eq!(::std::format!("{error:?}"), "Custom { kind: Other, error: \"\" }", "{label}: debug form");
}

/// A writer for the first chunk of `settings` that writes to `inner` under the name `name`.
fn assemble<'a>(settings: &'a Settings, chunk_size: u64, inner: File, name: OsString) -> ByteChunkWriter<'a> {
    let mut filename_iterator = FilenameIterator::new(&settings.prefix, &settings.suffix).unwrap();
    let _first = filename_iterator.next();
    ByteChunkWriter {
        settings,
        chunk_size,
        num_chunks_written: 0,
        num_bytes_remaining_in_current_chunk: chunk_size,
        inner: Writer::File(inner),
        filename_iterator,
        current_filename: name,
        error_reported: false,
    }
}

fn full_device() -> File {
    ::std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap()
}

/// The write end of a pipe whose read end is closed.
fn broken_pipe() -> File {
    let (reader, writer) = ::std::io::pipe().unwrap();
    ::std::mem::drop(reader);
    File::from(OwnedFd::from(writer))
}

fn set_nonblocking(fd: i32) {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    ::std::assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) }, 0, "F_SETFL O_NONBLOCK");
}

/// An empty one-page pipe with non-blocking ends: its read end, its write end and its capacity.
fn small_pipe() -> (::std::io::PipeReader, File, usize) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let capacity = unsafe { libc::fcntl(writer.as_raw_fd(), libc::F_SETPIPE_SZ, 4096) };
    ::std::assert!(capacity > 0, "F_SETPIPE_SZ");
    set_nonblocking(writer.as_raw_fd());
    set_nonblocking(reader.as_raw_fd());
    (reader, File::from(OwnedFd::from(writer)), capacity as usize)
}

/// Everything the pipe holds now.
fn drain(mut reader: ::std::io::PipeReader) -> Vec<u8> {
    let mut bytes = Vec::new();
    let mut block = [0u8; 4096];
    loop {
        match reader.read(&mut block) {
            Ok(0) => return bytes,
            Ok(count) => bytes.extend_from_slice(&block[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => return bytes,
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
}

/// Sets the uucore exit code and restores the previous one when dropped.
struct ExitCode(i32);

impl ExitCode {
    fn set(code: i32) -> Self {
        let previous = ::uucore::error::get_exit_code();
        ::uucore::error::set_exit_code(code);
        Self(previous)
    }
}

impl Drop for ExitCode {
    fn drop(&mut self) {
        ::uucore::error::set_exit_code(self.0);
    }
}

/// Descriptor 2 refers to the file `path` until `finish` or drop restores it.
struct StderrCapture {
    saved: i32,
    path: PathBuf,
}

impl StderrCapture {
    fn start(path: PathBuf) -> Self {
        let file = ::std::fs::OpenOptions::new().create(true).append(true).open(&path).unwrap();
        let saved = unsafe { libc::dup(2) };
        ::std::assert!(saved >= 0, "dup(2)");
        ::std::assert_eq!(unsafe { libc::dup2(file.as_raw_fd(), 2) }, 2, "dup2 onto descriptor 2");
        Self { saved, path }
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

    /// Restores descriptor 2 and returns the bytes written to it meanwhile.
    fn finish(mut self) -> Vec<u8> {
        self.restore();
        ::std::fs::read(&self.path).unwrap()
    }
}

impl Drop for StderrCapture {
    fn drop(&mut self) {
        self.restore();
    }
}
'''
CASES = {
    'bytes_go_to_the_current_chunk_and_their_count_is_returned': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(4, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let first = writer.write_chunk(b"hello").map_err(|error| error.to_string());
    let second = writer.write_chunk(b", world").map_err(|error| error.to_string());
    let printed = stderr.finish();
    ::std::assert_eq!((first, second), (Ok(5), Ok(7)), "returned counts");
    ::std::assert_eq!(::std::fs::read(part(dir.path(), "aa")).unwrap(), b"hello, world", "chunk bytes");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ::std::assert_eq!(writer.chunk_size, 4, "chunk_size");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, 4, "bytes remaining");
    ::std::assert_eq!(writer.num_chunks_written, 0, "chunks written");
    ::std::assert!(!writer.error_reported, "error_reported");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ''',
    'an_empty_slice_writes_nothing_and_returns_zero': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(4, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let inputs: [&[u8]; 5] = [b"", b"ab", b"", b"cd", b""];
    let results: Vec<Result<usize, String>> = inputs.iter()
        .map(|bytes| writer.write_chunk(bytes).map_err(|error| error.to_string())).collect();
    let printed = stderr.finish();
    ::std::assert_eq!(results, ::std::vec![Ok(0), Ok(2), Ok(0), Ok(2), Ok(0)], "returned counts");
    ::std::assert_eq!(::std::fs::read(part(dir.path(), "aa")).unwrap(), b"abcd", "chunk bytes");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert!(!writer.error_reported, "error_reported");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'the_chunk_limit_is_left_to_the_caller': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let result = writer.write_chunk(b"0123456789").map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(10), "returned count");
    ::std::assert_eq!(::std::fs::read(part(dir.path(), "aa")).unwrap(), b"0123456789", "chunk bytes");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, 2, "bytes remaining");
    ::std::assert_eq!(writer.num_chunks_written, 0, "chunks written");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ::std::assert!(::std::fs::symlink_metadata(part(dir.path(), "ab")).is_err(), "no second chunk");
    ''',
    'bytes_land_at_the_writer_offset_without_truncating_or_appending': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let target = dir.path().join("target");
    ::std::fs::write(&target, b"0123456789").unwrap();
    let inner = ::std::fs::OpenOptions::new().write(true).open(&target).unwrap();
    let mut writer = assemble(&settings, 4, inner, part(dir.path(), "aa"));
    let first = writer.write_chunk(b"ab").map_err(|error| error.to_string());
    let after_first = ::std::fs::read(&target).unwrap();
    let second = writer.write_chunk(b"cd").map_err(|error| error.to_string());
    ::std::assert_eq!((first, second), (Ok(2), Ok(2)), "returned counts");
    ::std::assert_eq!(after_first, b"ab23456789", "bytes after the first write");
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"abcd456789", "bytes after the second write");
    ::std::assert!(::std::fs::symlink_metadata(part(dir.path(), "aa")).is_err(), "no file at the chunk name");
    ''',
    'a_failing_write_is_reported_once_and_returned_as_an_empty_error': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let name = part(dir.path(), "aa");
    let mut writer = assemble(&settings, 4, full_device(), name.clone());
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let first = writer.write_chunk(b"abc");
    let after_first = (::uucore::error::get_exit_code(), writer.error_reported);
    ::uucore::error::set_exit_code(6);
    let second = writer.write_chunk(b"def");
    let printed = stderr.finish();
    assert_empty_other(&first.unwrap_err(), "first write");
    assert_empty_other(&second.unwrap_err(), "second write");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "No space left on device"), "stderr bytes");
    ::std::assert_eq!(after_first, (1, true), "exit code and mark after the first failure");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 6, "exit code after the second failure");
    ::std::assert!(writer.error_reported, "error_reported");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, 4, "bytes remaining");
    ::std::assert_eq!(writer.current_filename, name, "current file name");
    ''',
    'a_chunk_already_marked_as_reported_fails_silently': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = assemble(&settings, 4, full_device(), part(dir.path(), "aa"));
    writer.error_reported = true;
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let result = writer.write_chunk(b"abc");
    let printed = stderr.finish();
    assert_empty_other(&result.unwrap_err(), "write on a marked chunk");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ::std::assert!(writer.error_reported, "error_reported");
    ''',
    'a_broken_pipe_without_a_filter_is_reported': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let name = part(dir.path(), "aa");
    let mut writer = assemble(&settings, 4, broken_pipe(), name.clone());
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let result = writer.write_chunk(b"abc");
    let printed = stderr.finish();
    assert_empty_other(&result.unwrap_err(), "write to a closed pipe");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "Broken pipe"), "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 1, "uucore exit code");
    ::std::assert!(writer.error_reported, "error_reported");
    ''',
    'a_broken_pipe_with_a_filter_counts_every_byte_as_written': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_in(dir.path());
    settings.filter = Some(String::from("cat"));
    let mut writer = assemble(&settings, 4, broken_pipe(), part(dir.path(), "aa"));
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let inputs: [&[u8]; 3] = [b"abcdef", b"", b"x"];
    let results: Vec<Result<usize, String>> = inputs.iter()
        .map(|bytes| writer.write_chunk(bytes).map_err(|error| error.to_string())).collect();
    let printed = stderr.finish();
    ::std::assert_eq!(results, ::std::vec![Ok(6), Ok(0), Ok(1)], "returned counts");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ::std::assert!(!writer.error_reported, "error_reported");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, 4, "bytes remaining");
    ''',
    'other_errors_with_a_filter_are_still_reported': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_in(dir.path());
    settings.filter = Some(String::from("cat"));
    let name = part(dir.path(), "aa");
    let mut writer = assemble(&settings, 4, full_device(), name.clone());
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let result = writer.write_chunk(b"abc");
    let printed = stderr.finish();
    assert_empty_other(&result.unwrap_err(), "write to /dev/full with a filter");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "No space left on device"), "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 1, "uucore exit code");
    ::std::assert!(writer.error_reported, "error_reported");
    ''',
    'a_short_write_returns_the_count_the_writer_accepted': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let name = part(dir.path(), "aa");
    let (reader, inner, capacity) = small_pipe();
    let mut writer = assemble(&settings, 4, inner, name.clone());
    let block: Vec<u8> = (0..capacity + 100).map(|index| (index % 251) as u8).collect();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let short = writer.write_chunk(&block).map_err(|error| error.to_string());
    let after_short = (::uucore::error::get_exit_code(), writer.error_reported);
    let full = writer.write_chunk(b"z");
    let printed = stderr.finish();
    ::std::mem::drop(writer);
    let received = drain(reader);
    ::std::assert_eq!(short, Ok(capacity), "count returned for a block larger than the pipe");
    ::std::assert_eq!(after_short, (0, false), "exit code and mark after the short write");
    assert_empty_other(&full.unwrap_err(), "write to the full pipe");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "Resource temporarily unavailable"), "stderr bytes");
    ::std::assert!(received == block[..capacity], "pipe received {} bytes; expected the first {capacity} of the block",
        received.len());
    ::std::assert_eq!(::uucore::error::get_exit_code(), 1, "uucore exit code");
    ''',
}
