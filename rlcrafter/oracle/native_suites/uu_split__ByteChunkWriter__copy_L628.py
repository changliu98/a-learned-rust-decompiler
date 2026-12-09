"""Supplemental cases for uu_split::ByteChunkWriter::copy."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 24587
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::cell::RefCell;
use ::std::collections::VecDeque;
use ::std::ffi::OsString;
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Write};
use ::std::os::fd::{AsRawFd, OwnedFd};
use ::std::path::{Path, PathBuf};
use ::std::rc::Rc;
use ::uucore::display::Quotable;
use ::uucore::libc;

const CREATING: &[u8] = b"split-creating-file\n";
const OVERWRITE: &str = "split-error-would-overwrite-input";
const EXHAUSTED: &str = "split-error-output-file-suffixes-exhausted";

/// Settings parsed from `split OPTIONS... DIR/input DIR/part-`.
fn settings_in(dir: &Path, options: &[&str]) -> Settings {
    let mut args = ::std::vec![OsString::from("split")];
    args.extend(options.iter().map(|option| OsString::from(*option)));
    args.push(dir.join("input").into_os_string());
    args.push(dir.join("part-").into_os_string());
    let matches = uu_app().try_get_matches_from(args).unwrap();
    Settings::from(&matches, None).unwrap()
}

fn part(dir: &Path, suffix: &str) -> OsString {
    dir.join(::std::format!("part-{suffix}")).into_os_string()
}

/// Every `part-*` entry of `dir`, sorted by name, with its bytes escaped: a file's
/// bytes, `-> TARGET` for a symbolic link, `<directory>` for anything else.
fn chunks(dir: &Path) -> Vec<(String, String)> {
    let mut found = Vec::new();
    for entry in ::std::fs::read_dir(dir).unwrap() {
        let entry = entry.unwrap();
        let name = entry.file_name().to_string_lossy().into_owned();
        if !name.starts_with("part-") {
            continue;
        }
        let kind = entry.file_type().unwrap();
        let bytes = if kind.is_symlink() {
            ::std::format!("-> {}", ::std::fs::read_link(entry.path()).unwrap().display()).into_bytes()
        } else if kind.is_file() {
            ::std::fs::read(entry.path()).unwrap()
        } else {
            b"<directory>".to_vec()
        };
        found.push((name, bytes.escape_ascii().to_string()));
    }
    found.sort();
    found
}

fn expect_chunks(dir: &Path, expected: &[(&str, &[u8])], label: &str) {
    let expected: Vec<(String, String)> = expected.iter()
        .map(|(name, bytes)| (name.to_string(), bytes.escape_ascii().to_string())).collect();
    ::std::assert_eq!(chunks(dir), expected, "{label}: chunk files");
}

fn bytes_reader(bytes: &[u8]) -> Box<dyn Read> {
    Box::new(::std::io::Cursor::new(bytes.to_vec()))
}

/// The steps a scripted reader still has to answer with, and the buffer sizes it was offered.
struct Reads {
    steps: VecDeque<::std::io::Result<Vec<u8>>>,
    offered: Vec<usize>,
}

struct Scripted(Rc<RefCell<Reads>>);

impl Read for Scripted {
    fn read(&mut self, buf: &mut [u8]) -> ::std::io::Result<usize> {
        let mut reads = self.0.borrow_mut();
        reads.offered.push(buf.len());
        if buf.is_empty() {
            return Ok(0);
        }
        match reads.steps.pop_front() {
            None => Ok(0),
            Some(Err(error)) => Err(error),
            Some(Ok(mut bytes)) => {
                let count = bytes.len().min(buf.len());
                buf[..count].copy_from_slice(&bytes[..count]);
                if count < bytes.len() {
                    reads.steps.push_front(Ok(bytes.split_off(count)));
                }
                Ok(count)
            }
        }
    }
}

/// A boxed reader that answers with `steps` in order, then with end of input.
fn scripted(steps: Vec<::std::io::Result<Vec<u8>>>) -> (Box<dyn Read>, Rc<RefCell<Reads>>) {
    let reads = Rc::new(RefCell::new(Reads { steps: steps.into(), offered: Vec::new() }));
    (Box::new(Scripted(Rc::clone(&reads))), reads)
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

/// The stderr line naming the chunk shown as `shown` with the error text `text`.
fn line(shown: &str, text: &str) -> Vec<u8> {
    ::std::format!("{}: {}: {}\n", ::uucore::util_name(), shown, text).into_bytes()
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\" != \"{}\"", actual.escape_ascii(), expected.escape_ascii());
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

/// Descriptor 1 refers to `target` until dropped. Dropping moves whatever std still
/// buffers for stdout into `sink`, then restores descriptor 1.
struct StdoutRedirect {
    saved: i32,
    sink: File,
}

impl StdoutRedirect {
    fn to(target: &File, sink: &Path) -> Self {
        let sink = ::std::fs::OpenOptions::new().create(true).append(true).open(sink).unwrap();
        ::std::io::stdout().flush().unwrap();
        let saved = unsafe { libc::dup(1) };
        ::std::assert!(saved >= 0, "dup(1)");
        ::std::assert_eq!(unsafe { libc::dup2(target.as_raw_fd(), 1) }, 1, "dup2 onto descriptor 1");
        Self { saved, sink }
    }

    /// Descriptor 1 appends to the file `path`.
    fn capture(path: &Path) -> Self {
        let target = ::std::fs::OpenOptions::new().create(true).append(true).open(path).unwrap();
        Self::to(&target, path)
    }
}

impl Drop for StdoutRedirect {
    fn drop(&mut self) {
        unsafe { libc::dup2(self.sink.as_raw_fd(), 1) };
        let _ = ::std::io::stdout().flush();
        unsafe {
            libc::dup2(self.saved, 1);
            libc::close(self.saved);
        }
    }
}

struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: &str) -> Self {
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
'''
CASES = {
    'exact_multiples_fill_every_chunk_and_leave_no_empty_tail': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let mut reader = bytes_reader(b"abcdef");
    let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"abc"), ("part-ab", b"def")], "six bytes in chunks of three");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (1, 0),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "ab"), "current file name");
    ::std::assert!(!writer.error_reported, "error_reported");
    ''',
    'chunk_boundaries_do_not_depend_on_the_block_size': r'''
    let root = ::tempfile::tempdir().unwrap();
    for io_blksize in [1, 2, 3, 4, 5, 9, 10, 11, 8192] {
        let dir = root.path().join(::std::format!("block-{io_blksize}"));
        ::std::fs::create_dir(&dir).unwrap();
        let settings = settings_in(&dir, &[]);
        let mut writer = ByteChunkWriter::new(4, &settings).unwrap();
        let mut reader = bytes_reader(b"abcdefghij");
        let result = writer.copy(&mut reader, io_blksize).map_err(|error| error.to_string());
        let label = ::std::format!("io_blksize {io_blksize}");
        ::std::assert_eq!(result, Ok(()), "{label}: copy result");
        expect_chunks(&dir, &[("part-aa", b"abcd"), ("part-ab", b"efgh"), ("part-ac", b"ij")], &label);
        ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (2, 2),
            "{label}: chunks written and bytes remaining");
        ::std::assert_eq!(writer.current_filename, part(&dir, "ac"), "{label}: current file name");
    }
    ''',
    'empty_input_keeps_only_the_empty_first_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(5, &settings).unwrap();
    let (mut reader, reads) = scripted(::std::vec![]);
    let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"")], "empty input");
    ::std::assert_eq!(reads.borrow().offered, [8], "buffer sizes offered to the reader");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (0, 5),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ''',
    'a_zero_block_size_reads_into_an_empty_buffer_and_copies_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let (mut reader, reads) = scripted(::std::vec![Ok(b"abc".to_vec())]);
    let result = writer.copy(&mut reader, 0).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"")], "io_blksize 0");
    ::std::assert_eq!(reads.borrow().offered, [0], "buffer sizes offered to the reader");
    ::std::assert_eq!(reads.borrow().steps.len(), 1, "scripted reads left");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (0, 3),
        "chunks written and bytes remaining");
    ''',
    'every_read_offers_one_block_and_short_reads_are_used_as_they_come': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let (mut reader, reads) = scripted(::std::vec![Ok(b"ab".to_vec()), Ok(b"c".to_vec()), Ok(b"defgh".to_vec())]);
    let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"ab"), ("part-ab", b"cd"), ("part-ac", b"ef"), ("part-ad", b"gh")],
        "reads of 2, 1 and 5 bytes");
    ::std::assert_eq!(reads.borrow().offered, [8, 8, 8, 8], "buffer sizes offered to the reader");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (3, 0),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "ad"), "current file name");
    ''',
    'the_current_chunk_keeps_its_remaining_capacity_across_calls': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let mut first = bytes_reader(b"ab");
    let first_result = writer.copy(&mut first, 8).map_err(|error| error.to_string());
    let after_first = (writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk);
    let chunks_after_first = chunks(dir.path());
    let mut second = bytes_reader(b"cdefghij");
    let second_result = writer.copy(&mut second, 8).map_err(|error| error.to_string());
    ::std::assert_eq!((first_result, second_result), (Ok(()), Ok(())), "copy results");
    ::std::assert_eq!(after_first, (0, 1), "chunks written and bytes remaining after two bytes");
    ::std::assert_eq!(chunks_after_first, ::std::vec![(String::from("part-aa"), String::from("ab"))],
        "chunk files after two bytes");
    expect_chunks(dir.path(), &[("part-aa", b"abc"), ("part-ab", b"def"), ("part-ac", b"ghi"), ("part-ad", b"j")],
        "after ten bytes");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (3, 2),
        "chunks written and bytes remaining after ten bytes");
    ''',
    'a_full_chunk_rotates_only_when_more_bytes_arrive': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let inputs: [&[u8]; 3] = [b"abc", b"", b"d"];
    let mut states = Vec::new();
    for input in inputs {
        let mut reader = bytes_reader(input);
        let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
        states.push((result, chunks(dir.path()).len(), writer.num_chunks_written,
            writer.num_bytes_remaining_in_current_chunk));
    }
    ::std::assert_eq!(states, ::std::vec![(Ok(()), 1, 0, 0), (Ok(()), 1, 0, 0), (Ok(()), 2, 1, 2)],
        "result, chunk files, chunks written and bytes remaining after each call");
    expect_chunks(dir.path(), &[("part-aa", b"abc"), ("part-ab", b"d")], "final chunk files");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "ab"), "current file name");
    ''',
    'rotation_counts_on_from_the_writer_state_and_resets_to_the_chunk_size': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let custom = dir.path().join("custom-target");
    let mut writer = assemble(&settings, 4, File::create(&custom).unwrap(), OsString::from("custom name"));
    writer.num_bytes_remaining_in_current_chunk = 0;
    writer.num_chunks_written = 7;
    writer.error_reported = true;
    let mut reader = bytes_reader(b"abcdef");
    let result = writer.copy(&mut reader, 16).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-ab", b"abcd"), ("part-ac", b"ef")], "chunk files");
    ::std::assert_eq!(::std::fs::read(&custom).unwrap(), b"", "bytes in the file of the full chunk");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (9, 2),
        "chunks written and bytes remaining");
    ::std::assert!(!writer.error_reported, "error_reported after a new chunk");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "ac"), "current file name");
    ''',
    'a_chunk_that_is_not_left_keeps_its_reported_mark': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(10, &settings).unwrap();
    writer.error_reported = true;
    let mut reader = bytes_reader(b"abc");
    let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"abc")], "chunk files");
    ::std::assert!(writer.error_reported, "error_reported");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (0, 7),
        "chunks written and bytes remaining");
    ''',
    'suffix_exhaustion_stops_the_copy_after_the_last_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &["-a", "1", "--numeric-suffixes=7"]);
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let (mut reader, reads) = scripted(::std::vec![Ok(b"abcdefg".to_vec()), Ok(b"unread".to_vec())]);
    let result = writer.copy(&mut reader, 16);
    let printed = stderr.finish();
    let error = result.unwrap_err();
    ::std::assert_eq!((error.kind(), error.to_string()), (ErrorKind::Other, String::from(EXHAUSTED)), "error kind and text");
    expect_chunks(dir.path(), &[("part-7", b"ab"), ("part-8", b"cd"), ("part-9", b"ef")], "chunk files");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (3, 2),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "9"), "current file name");
    ::std::assert!(!writer.error_reported, "error_reported");
    ::std::assert_eq!(reads.borrow().offered, [16], "buffer sizes offered to the reader");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'a_new_chunk_that_is_the_input_is_refused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_in(dir.path(), &[]);
    settings.input = part(dir.path(), "ab");
    ::std::fs::write(part(dir.path(), "ab"), b"precious input").unwrap();
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut reader = bytes_reader(b"abcd");
    let result = writer.copy(&mut reader, 8);
    let printed = stderr.finish();
    let error = result.unwrap_err();
    ::std::assert_eq!((error.kind(), error.to_string()), (ErrorKind::Other, String::from(OVERWRITE)), "error kind and text");
    expect_chunks(dir.path(), &[("part-aa", b"ab"), ("part-ab", b"precious input")], "chunk files");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (1, 2),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ::std::assert!(!writer.error_reported, "error_reported");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'a_new_chunk_that_cannot_be_opened_stops_the_copy': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    ::std::fs::create_dir(part(dir.path(), "ab")).unwrap();
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut reader = bytes_reader(b"abcd");
    let result = writer.copy(&mut reader, 8);
    let printed = stderr.finish();
    let error = result.unwrap_err();
    let second = part(dir.path(), "ab");
    let expected = ::std::format!("{}: Is a directory", second.as_os_str().quote());
    ::std::assert_eq!((error.kind(), error.to_string()), (ErrorKind::Other, expected), "error kind and text");
    expect_chunks(dir.path(), &[("part-aa", b"ab"), ("part-ab", b"<directory>")], "chunk files");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (1, 2),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ::std::assert!(!writer.error_reported, "error_reported");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'existing_later_chunks_are_truncated_only_when_reached': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    ::std::fs::write(part(dir.path(), "ab"), b"old second chunk").unwrap();
    ::std::fs::write(part(dir.path(), "ac"), b"old third chunk").unwrap();
    let mut writer = ByteChunkWriter::new(2, &settings).unwrap();
    let mut reader = bytes_reader(b"abc");
    let result = writer.copy(&mut reader, 8).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "copy result");
    expect_chunks(dir.path(), &[("part-aa", b"ab"), ("part-ab", b"c"), ("part-ac", b"old third chunk")], "chunk files");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "ab"), "current file name");
    ''',
    'read_errors_end_the_copy_unchanged_after_the_bytes_before_them': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let (mut reader, reads) = scripted(::std::vec![
        Ok(b"abcde".to_vec()),
        Err(::std::io::Error::other("read failed")),
        Ok(b"unread".to_vec()),
    ]);
    let result = writer.copy(&mut reader, 8);
    let printed = stderr.finish();
    let error = result.unwrap_err();
    ::std::assert_eq!((error.kind(), error.to_string()), (ErrorKind::Other, String::from("read failed")),
        "error kind and text");
    expect_chunks(dir.path(), &[("part-aa", b"abc"), ("part-ab", b"de")], "chunk files");
    ::std::assert_eq!(reads.borrow().offered, [8, 8], "buffer sizes offered to the reader");
    ::std::assert_eq!(reads.borrow().steps.len(), 1, "scripted reads left");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (1, 1),
        "chunks written and bytes remaining");
    ::std::assert!(!writer.error_reported, "error_reported");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'interrupted_reads_are_returned_not_retried': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let (mut reader, reads) = scripted(::std::vec![
        Err(::std::io::Error::from(ErrorKind::Interrupted)),
        Ok(b"abc".to_vec()),
    ]);
    let result = writer.copy(&mut reader, 8);
    let error = result.unwrap_err();
    ::std::assert_eq!(error.kind(), ErrorKind::Interrupted, "error kind");
    expect_chunks(dir.path(), &[("part-aa", b"")], "chunk files");
    ::std::assert_eq!(reads.borrow().offered, [8], "buffer sizes offered to the reader");
    ::std::assert_eq!(reads.borrow().steps.len(), 1, "scripted reads left");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (0, 3),
        "chunks written and bytes remaining");
    ''',
    'write_failures_are_reported_once_and_stop_the_copy': r'''
    let root = ::tempfile::tempdir().unwrap();
    let first_dir = root.path().join("first");
    let second_dir = root.path().join("second");
    ::std::fs::create_dir(&first_dir).unwrap();
    ::std::fs::create_dir(&second_dir).unwrap();
    ::std::os::unix::fs::symlink("/dev/full", part(&first_dir, "aa")).unwrap();
    ::std::os::unix::fs::symlink("/dev/full", part(&second_dir, "ab")).unwrap();
    let first_settings = settings_in(&first_dir, &[]);
    let second_settings = settings_in(&second_dir, &[]);
    let mut first = ByteChunkWriter::new(4, &first_settings).unwrap();
    let mut second = ByteChunkWriter::new(2, &second_settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(root.path().join("stderr"));
    let (mut first_reader, first_reads) = scripted(::std::vec![Ok(b"abcdef".to_vec()), Ok(b"unread".to_vec())]);
    let first_result = first.copy(&mut first_reader, 8);
    let exit_after_first = ::uucore::error::get_exit_code();
    ::uucore::error::set_exit_code(0);
    let mut second_reader = bytes_reader(b"abcd");
    let second_result = second.copy(&mut second_reader, 8);
    let printed = stderr.finish();
    let expected = [
        line(part(&first_dir, "aa").to_str().unwrap(), "No space left on device"),
        line(part(&second_dir, "ab").to_str().unwrap(), "No space left on device"),
    ].concat();
    assert_bytes(&printed, &expected, "stderr bytes");
    for (label, result) in [("first chunk on /dev/full", first_result), ("second chunk on /dev/full", second_result)] {
        let error = result.unwrap_err();
        ::std::assert_eq!((error.kind(), error.to_string(), error.raw_os_error()), (ErrorKind::Other, String::new(), None),
            "{label}: returned error");
    }
    ::std::assert_eq!((exit_after_first, ::uucore::error::get_exit_code()), (1, 1), "exit codes after each copy");
    ::std::assert_eq!((first.num_chunks_written, first.num_bytes_remaining_in_current_chunk, first.error_reported),
        (0, 4, true), "first writer: chunks written, bytes remaining and error_reported");
    ::std::assert_eq!(first_reads.borrow().offered, [8], "buffer sizes offered to the first reader");
    expect_chunks(&first_dir, &[("part-aa", b"-> /dev/full")], "first directory");
    ::std::assert_eq!((second.num_chunks_written, second.num_bytes_remaining_in_current_chunk, second.error_reported),
        (1, 2, true), "second writer: chunks written, bytes remaining and error_reported");
    ::std::assert_eq!(second.current_filename, part(&second_dir, "ab"), "second writer: current file name");
    expect_chunks(&second_dir, &[("part-aa", b"ab"), ("part-ab", b"-> /dev/full")], "second directory");
    ''',
    'verbose_mode_announces_each_new_chunk_on_stdout': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let new_out = dir.path().join("stdout-new");
    let copy_out = dir.path().join("stdout-copy");
    let settings = settings_in(dir.path(), &["--verbose"]);
    let mut writer = {
        let _stdout = StdoutRedirect::capture(&new_out);
        ByteChunkWriter::new(2, &settings).unwrap()
    };
    let mut reader = bytes_reader(b"abcde");
    let result = {
        let _stdout = StdoutRedirect::capture(&copy_out);
        writer.copy(&mut reader, 8).map_err(|error| error.to_string())
    };
    ::std::assert_eq!(result, Ok(()), "copy result");
    assert_bytes(&::std::fs::read(&new_out).unwrap(), CREATING, "stdout bytes while creating the writer");
    assert_bytes(&::std::fs::read(&copy_out).unwrap(), &[CREATING, CREATING].concat(), "stdout bytes during the copy");
    expect_chunks(dir.path(), &[("part-aa", b"ab"), ("part-ab", b"cd"), ("part-ac", b"e")], "chunk files");
    ''',
    'localized_announcements_name_each_new_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let new_out = dir.path().join("stdout-new");
    let copy_out = dir.path().join("stdout-copy");
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let settings = settings_in(dir.path(), &["--verbose"]);
    let mut writer = {
        let _stdout = StdoutRedirect::capture(&new_out);
        ByteChunkWriter::new(2, &settings).unwrap()
    };
    let mut reader = bytes_reader(b"abcde");
    let result = {
        let _stdout = StdoutRedirect::capture(&copy_out);
        writer.copy(&mut reader, 8).map_err(|error| error.to_string())
    };
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    ::std::assert_eq!(result, Ok(()), "copy result");
    let announce = |suffix: &str| ::std::format!("creating file {}\n", part(dir.path(), suffix).as_os_str().quote());
    ::std::assert_eq!(String::from_utf8(::std::fs::read(&new_out).unwrap()).unwrap(), announce("aa"),
        "stdout text while creating the writer");
    ::std::assert_eq!(String::from_utf8(::std::fs::read(&copy_out).unwrap()).unwrap(),
        [announce("ab"), announce("ac")].concat(), "stdout text during the copy");
    ''',
    'a_failed_announcement_stops_before_the_next_chunk_exists': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &["--verbose"]);
    let mut writer = {
        let _stdout = StdoutRedirect::capture(&dir.path().join("stdout"));
        ByteChunkWriter::new(2, &settings).unwrap()
    };
    let full = ::std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut reader = bytes_reader(b"abc");
    let result = {
        let _stdout = StdoutRedirect::to(&full, &dir.path().join("stdout-left-over"));
        writer.copy(&mut reader, 8)
    };
    let printed = stderr.finish();
    let error = result.unwrap_err();
    ::std::assert_eq!(error.raw_os_error(), Some(libc::ENOSPC), "raw OS error");
    expect_chunks(dir.path(), &[("part-aa", b"ab")], "chunk files");
    ::std::assert_eq!((writer.num_chunks_written, writer.num_bytes_remaining_in_current_chunk), (1, 2),
        "chunks written and bytes remaining");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ::std::assert!(!writer.error_reported, "error_reported");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
    'short_writes_drop_the_rest_of_the_block': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let (large_reader, large_inner, capacity) = small_pipe();
    let (tight_reader, tight_inner, tight_capacity) = small_pipe();
    let block: Vec<u8> = (0..capacity + 10).map(|index| (index % 251) as u8).collect();
    let mut large = assemble(&settings, 10 * capacity as u64, large_inner, part(dir.path(), "aa"));
    let mut tight = assemble(&settings, capacity as u64 + 5, tight_inner, part(dir.path(), "aa"));
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let (mut large_source, large_reads) = scripted(::std::vec![Ok(block.clone())]);
    let large_result = large.copy(&mut large_source, capacity + 10).map_err(|error| error.to_string());
    let (mut tight_source, tight_reads) = scripted(::std::vec![Ok(block.clone())]);
    let tight_result = tight.copy(&mut tight_source, capacity + 10).map_err(|error| error.to_string());
    let printed = stderr.finish();
    let large_state = (large.num_chunks_written, large.num_bytes_remaining_in_current_chunk, large.error_reported);
    let tight_state = (tight.num_chunks_written, tight.num_bytes_remaining_in_current_chunk, tight.error_reported);
    ::std::mem::drop(large);
    ::std::mem::drop(tight);
    let large_received = drain(large_reader);
    let tight_received = drain(tight_reader);
    ::std::assert_eq!(tight_capacity, capacity, "pipe capacities");
    ::std::assert_eq!((large_result, tight_result), (Ok(()), Ok(())), "copy results");
    ::std::assert_eq!(large_state, (0, 9 * capacity as u64, false),
        "chunks written, bytes remaining and error_reported after a short write within the chunk");
    ::std::assert_eq!(tight_state, (0, 5, false),
        "chunks written, bytes remaining and error_reported after a short write that was to fill the chunk");
    ::std::assert!(large_received == block[..capacity], "pipe received {} bytes; expected the first {capacity} of the block",
        large_received.len());
    ::std::assert!(tight_received == block[..capacity], "pipe received {} bytes; expected the first {capacity} of the block",
        tight_received.len());
    ::std::assert_eq!(large_reads.borrow().offered, [capacity + 10, capacity + 10], "buffer sizes offered to the first reader");
    ::std::assert_eq!(tight_reads.borrow().offered, [capacity + 10, capacity + 10], "buffer sizes offered to the second reader");
    ::std::assert!(chunks(dir.path()).is_empty(), "no chunk files");
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 0, "uucore exit code");
    ''',
}
