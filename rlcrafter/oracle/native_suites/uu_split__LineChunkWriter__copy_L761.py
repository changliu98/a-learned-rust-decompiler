"""Supplemental cases for uu_split::LineChunkWriter::copy."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 30469
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::collections::VecDeque;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::path::Path;
use ::uucore::libc;

const EXHAUSTED: &str = "split-error-output-file-suffixes-exhausted";
const OVERWRITE: &str = "split-error-would-overwrite-input";
const NO_OPTIONS: [&str; 0] = [];

/// Settings parsed from `split OPTIONS INPUT PREFIX`.
fn settings_for<S: AsRef<OsStr>>(input: impl AsRef<OsStr>, prefix: impl AsRef<OsStr>, options: &[S]) -> Settings {
    let mut args = ::std::vec![OsString::from("split")];
    args.extend(options.iter().map(|option| option.as_ref().to_os_string()));
    args.push(input.as_ref().to_os_string());
    args.push(prefix.as_ref().to_os_string());
    let matches = match uu_app().try_get_matches_from(args) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("split arguments: {error}"),
    };
    match Settings::from(&matches, None) {
        Ok(settings) => settings,
        Err(error) => ::std::panic!("split settings: {error}"),
    }
}

fn writer_for(settings: &Settings, chunk_size: u64) -> LineChunkWriter<'_> {
    match LineChunkWriter::new(chunk_size, settings) {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("LineChunkWriter::new({chunk_size}): {error}"),
    }
}

fn copy_from(writer: &mut LineChunkWriter<'_>, reader: &mut Box<dyn Read>, io_blksize: usize) -> ::std::io::Result<()> {
    writer.copy(reader, io_blksize)
}

fn bytes_reader(bytes: &[u8]) -> Box<dyn Read> {
    Box::new(::std::io::Cursor::new(bytes.to_vec()))
}

/// Answers each read with the next scripted result (split to fit the buffer), then end of input.
struct Scripted(VecDeque<::std::io::Result<Vec<u8>>>);

impl Read for Scripted {
    fn read(&mut self, buf: &mut [u8]) -> ::std::io::Result<usize> {
        match self.0.pop_front() {
            None => Ok(0),
            Some(Err(error)) => Err(error),
            Some(Ok(mut bytes)) => {
                let count = bytes.len().min(buf.len());
                buf[..count].copy_from_slice(&bytes[..count]);
                if count < bytes.len() {
                    self.0.push_front(Ok(bytes.split_off(count)));
                }
                Ok(count)
            }
        }
    }
}

fn scripted(steps: Vec<::std::io::Result<Vec<u8>>>) -> Box<dyn Read> {
    Box::new(Scripted(steps.into()))
}

fn rest(reader: &mut Box<dyn Read>) -> Vec<u8> {
    let mut bytes = Vec::new();
    reader.read_to_end(&mut bytes).unwrap();
    bytes
}

/// Each entry of `dir` with its bytes, ASCII-escaped, sorted by name.
fn contents(dir: &Path) -> Vec<(String, String)> {
    let mut files: Vec<(String, String)> = ::std::fs::read_dir(dir).unwrap().map(|entry| {
        let entry = entry.unwrap();
        (entry.file_name().to_string_lossy().into_owned(), ::std::fs::read(entry.path()).unwrap().escape_ascii().to_string())
    }).collect();
    files.sort();
    files
}

fn files<B: AsRef<[u8]>>(expected: &[(&str, B)]) -> Vec<(String, String)> {
    let mut files: Vec<(String, String)> = expected.iter()
        .map(|(name, bytes)| (name.to_string(), bytes.as_ref().escape_ascii().to_string())).collect();
    files.sort();
    files
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn subdirectory(dir: &Path, name: &str) -> ::std::path::PathBuf {
    let path = dir.join(name);
    ::std::fs::create_dir(&path).unwrap();
    path
}

fn assert_state(writer: &LineChunkWriter<'_>, chunk_size: u64, chunks_written: u64, remaining: u64, label: &str) {
    ::std::assert_eq!(writer.chunk_size, chunk_size, "{label}: chunk_size");
    ::std::assert_eq!(writer.num_chunks_written, chunks_written, "{label}: num_chunks_written");
    ::std::assert_eq!(writer.num_lines_remaining_in_current_chunk, remaining,
        "{label}: num_lines_remaining_in_current_chunk");
}

fn assert_error(result: ::std::io::Result<()>, kind: ErrorKind, raw: Option<i32>, text: &str, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), raw, "{label}: raw OS error");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

/// Copies `data` into a new writer under `dir/label` and checks the chunk files and counters.
fn check_copy(dir: &Path, label: &str, options: &[&str], chunk_size: u64, data: &[u8], io_blksize: usize,
              expected: &[(&str, &str)], chunks_written: u64, remaining: u64) {
    let sub = subdirectory(dir, label);
    let settings = settings_for(sub.join("input"), sub.join("part-"), options);
    let mut writer = writer_for(&settings, chunk_size);
    let mut reader = bytes_reader(data);
    let result = copy_from(&mut writer, &mut reader, io_blksize);
    ::std::assert!(result.is_ok(), "{label}: copy returned {result:?}");
    ::std::assert_eq!(contents(&sub), files(expected), "{label}: chunk files");
    assert_state(&writer, chunk_size, chunks_written, remaining, label);
    ::std::assert_eq!(rest(&mut reader), b"", "{label}: unread input");
}

/// Points descriptor 1 at an unnamed file in `dir` until finished or dropped.
struct StdoutCapture {
    saved: i32,
    file: File,
}

impl StdoutCapture {
    fn start(dir: &Path) -> Self {
        let file = ::tempfile::tempfile_in(dir).unwrap();
        ::std::io::stdout().flush().unwrap();
        let saved = unsafe { libc::dup(1) };
        ::std::assert!(saved >= 0, "dup(1)");
        ::std::assert_eq!(unsafe { libc::dup2(file.as_raw_fd(), 1) }, 1, "dup2 onto descriptor 1");
        Self { saved, file }
    }

    fn restore(&mut self) {
        if self.saved >= 0 {
            let _ = ::std::io::stdout().flush();
            unsafe {
                libc::dup2(self.saved, 1);
                libc::close(self.saved);
            }
            self.saved = -1;
        }
    }

    fn finish(mut self) -> Vec<u8> {
        self.restore();
        let mut bytes = Vec::new();
        self.file.seek(SeekFrom::Start(0)).unwrap();
        self.file.read_to_end(&mut bytes).unwrap();
        bytes
    }
}

impl Drop for StdoutCapture {
    fn drop(&mut self) {
        self.restore();
    }
}

'''
CASES = {
    'lines_fill_each_chunk_across_read_block_sizes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let expected = [("part-aa", "1\n22\n"), ("part-ab", "333\n4444\n"), ("part-ac", "55555\n")];
    for (io_blksize, chunks_written) in [(1, 0), (2, 0), (3, 0), (5, 1), (7, 1), (64, 2), (8192, 2)] {
        check_copy(dir.path(), &::std::format!("blocks-of-{io_blksize}"), &NO_OPTIONS, 2, b"1\n22\n333\n4444\n55555\n",
            io_blksize, &expected, chunks_written, 1);
    }
    ''',
    'a_filled_last_chunk_opens_no_further_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_copy(dir.path(), "two-line-chunks", &NO_OPTIONS, 2, b"a\nb\nc\nd\n", 8192,
        &[("part-aa", "a\nb\n"), ("part-ab", "c\nd\n")], 1, 0);
    check_copy(dir.path(), "one-line-chunk", &NO_OPTIONS, 1, b"x\n", 8192, &[("part-aa", "x\n")], 0, 0);
    check_copy(dir.path(), "three-line-chunk-read-in-pairs", &NO_OPTIONS, 3, b"a\nb\nc\n", 2,
        &[("part-aa", "a\nb\nc\n")], 0, 0);
    check_copy(dir.path(), "blank-lines", &NO_OPTIONS, 2, b"\n\n\n\n\n", 8192,
        &[("part-aa", "\n\n"), ("part-ab", "\n\n"), ("part-ac", "\n")], 2, 1);
    ''',
    'empty_input_and_a_zero_block_size_write_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 4);
    let mut empty = bytes_reader(b"");
    let empty_result = copy_from(&mut writer, &mut empty, 8192);
    let mut unread = bytes_reader(b"a\nb\n");
    let zero_result = copy_from(&mut writer, &mut unread, 0);
    ::std::assert!(empty_result.is_ok(), "empty input: copy returned {empty_result:?}");
    ::std::assert!(zero_result.is_ok(), "zero block size: copy returned {zero_result:?}");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "")]), "chunk files");
    assert_state(&writer, 4, 0, 4, "after empty input and a zero block size");
    ::std::assert_eq!(rest(&mut unread), b"a\nb\n", "input left by the zero block size");
    ''',
    'bytes_after_the_last_separator_stay_in_or_open_a_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_copy(dir.path(), "partial-line-fits", &NO_OPTIONS, 2, b"a\nb", 8192, &[("part-aa", "a\nb")], 0, 1);
    check_copy(dir.path(), "partial-line-after-a-full-chunk", &NO_OPTIONS, 1, b"a\nb", 8192,
        &[("part-aa", "a\n"), ("part-ab", "b")], 0, 1);
    check_copy(dir.path(), "two-lines-and-a-partial-line", &NO_OPTIONS, 1, b"a\nb\nc", 8192,
        &[("part-aa", "a\n"), ("part-ab", "b\n"), ("part-ac", "c")], 1, 1);
    check_copy(dir.path(), "no-separator", &NO_OPTIONS, 1, b"abc", 8192, &[("part-aa", "abc")], 0, 1);
    check_copy(dir.path(), "no-separator-in-small-reads", &NO_OPTIONS, 1, b"abcde", 2, &[("part-aa", "abcde")], 0, 1);
    ''',
    'the_configured_separator_ends_records': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_copy(dir.path(), "colon", &["-t", ":"], 2, b"a\nb:c:d\n:e", 8192,
        &[("part-aa", "a\nb:c:"), ("part-ab", "d\n:e")], 1, 1);
    check_copy(dir.path(), "nul", &["-t", "\\0"], 1, b"x\0y\nz\0w", 8192,
        &[("part-aa", "x\0"), ("part-ab", "y\nz\0"), ("part-ac", "w")], 1, 1);
    check_copy(dir.path(), "newline-explicit", &["-t", "\n"], 1, b"p\0q\nr", 3,
        &[("part-aa", "p\0q\n"), ("part-ab", "r")], 0, 1);
    ''',
    'non_text_bytes_pass_through_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 1);
    let mut reader = bytes_reader(b"\xff\x00\r\n\xfe\x80\n\xc3");
    let result = copy_from(&mut writer, &mut reader, 8192);
    ::std::assert!(result.is_ok(), "copy returned {result:?}");
    ::std::assert_eq!(contents(dir.path()),
        files(&[("part-aa", &b"\xff\x00\r\n"[..]), ("part-ab", &b"\xfe\x80\n"[..]), ("part-ac", &b"\xc3"[..])]),
        "chunk files");
    assert_state(&writer, 1, 1, 1, "after non-text bytes");
    ''',
    'successive_copies_continue_the_chunk_state': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 3);
    let mut first = bytes_reader(b"a\nb\n");
    let first_result = copy_from(&mut writer, &mut first, 8192);
    ::std::assert!(first_result.is_ok(), "first copy returned {first_result:?}");
    assert_state(&writer, 3, 0, 1, "after the first copy");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "a\nb\n")]), "chunk files after the first copy");
    let mut second = bytes_reader(b"c\nd\ne\n");
    let second_result = copy_from(&mut writer, &mut second, 8192);
    ::std::assert!(second_result.is_ok(), "second copy returned {second_result:?}");
    assert_state(&writer, 3, 1, 1, "after the second copy");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "a\nb\nc\n"), ("part-ab", "d\ne\n")]),
        "chunk files after the second copy");
    let mut third = bytes_reader(b"f");
    let third_result = copy_from(&mut writer, &mut third, 8192);
    ::std::assert!(third_result.is_ok(), "third copy returned {third_result:?}");
    assert_state(&writer, 3, 1, 1, "after the third copy");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "a\nb\nc\n"), ("part-ab", "d\ne\nf")]),
        "chunk files after the third copy");
    let mut fourth = bytes_reader(b"\ng\n");
    let fourth_result = copy_from(&mut writer, &mut fourth, 8192);
    ::std::assert!(fourth_result.is_ok(), "fourth copy returned {fourth_result:?}");
    assert_state(&writer, 3, 2, 2, "after the fourth copy");
    ::std::assert_eq!(contents(dir.path()),
        files(&[("part-aa", "a\nb\nc\n"), ("part-ab", "d\ne\nf\n"), ("part-ac", "g\n")]), "chunk files after the fourth copy");
    ''',
    'each_read_is_split_where_the_reader_ends_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 2);
    let mut reader = scripted(::std::vec![Ok(b"ab".to_vec()), Ok(b"c\nd".to_vec()), Ok(b"\n".to_vec()),
        Ok(b"e\nf\ng".to_vec()), Ok(b"\n\n".to_vec())]);
    let result = copy_from(&mut writer, &mut reader, 8192);
    ::std::assert!(result.is_ok(), "copy returned {result:?}");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "abc\nd\n"), ("part-ab", "e\nf\n"), ("part-ac", "g\n\n")]),
        "chunk files");
    assert_state(&writer, 2, 1, 0, "after the scripted reads");
    ''',
    'read_errors_end_the_copy_after_the_bytes_already_read': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let failing = subdirectory(dir.path(), "failing");
    let settings = settings_for(failing.join("input"), failing.join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 5);
    let mut reader = scripted(::std::vec![Ok(b"a\nb".to_vec()), Err(::std::io::Error::other("read failed")),
        Ok(b"c\n".to_vec())]);
    let result = copy_from(&mut writer, &mut reader, 8192);
    assert_error(result, ErrorKind::Other, None, "read failed", "read error after a\\nb");
    ::std::assert_eq!(contents(&failing), files(&[("part-aa", "a\nb")]), "chunk files after the read error");
    assert_state(&writer, 5, 0, 4, "after the read error");
    ::std::assert_eq!(rest(&mut reader), b"c\n", "input after the read error");
    let interrupted_dir = subdirectory(dir.path(), "interrupted");
    let interrupted_settings = settings_for(interrupted_dir.join("input"), interrupted_dir.join("part-"), &NO_OPTIONS);
    let mut interrupted_writer = writer_for(&interrupted_settings, 5);
    let mut interrupted = scripted(::std::vec![Err(::std::io::Error::new(ErrorKind::Interrupted, "interrupted read")),
        Ok(b"x\n".to_vec())]);
    let interrupted_result = copy_from(&mut interrupted_writer, &mut interrupted, 8192);
    assert_error(interrupted_result, ErrorKind::Interrupted, None, "interrupted read", "interrupted first read");
    ::std::assert_eq!(contents(&interrupted_dir), files(&[("part-aa", "")]), "chunk files after the interrupted read");
    assert_state(&interrupted_writer, 5, 0, 5, "after the interrupted read");
    ::std::assert_eq!(rest(&mut interrupted), b"x\n", "input after the interrupted read");
    ''',
    'write_errors_are_returned_without_counting_the_line': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let full = ::std::io::Error::from_raw_os_error(libc::ENOSPC);
    let lines = subdirectory(dir.path(), "lines");
    ::std::os::unix::fs::symlink("/dev/full", lines.join("part-aa")).unwrap();
    let settings = settings_for(lines.join("input"), lines.join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 3);
    let mut reader = bytes_reader(b"a\nb\n");
    let result = copy_from(&mut writer, &mut reader, 8192);
    assert_error(result, full.kind(), Some(libc::ENOSPC), &full.to_string(), "line written to /dev/full");
    assert_state(&writer, 3, 0, 3, "after the failed line write");
    ::std::assert_eq!(listing(&lines), ::std::vec![OsString::from("part-aa")], "line entries");
    ::std::assert_eq!(::std::fs::read_link(lines.join("part-aa")).unwrap(), Path::new("/dev/full"), "line link text");
    let tail = subdirectory(dir.path(), "tail");
    ::std::os::unix::fs::symlink("/dev/full", tail.join("part-aa")).unwrap();
    let tail_settings = settings_for(tail.join("input"), tail.join("part-"), &NO_OPTIONS);
    let mut tail_writer = writer_for(&tail_settings, 3);
    let mut tail_reader = bytes_reader(b"abc");
    let tail_result = copy_from(&mut tail_writer, &mut tail_reader, 8192);
    assert_error(tail_result, full.kind(), Some(libc::ENOSPC), &full.to_string(), "partial line written to /dev/full");
    assert_state(&tail_writer, 3, 0, 3, "after the failed partial-line write");
    ::std::assert_eq!(listing(&tail), ::std::vec![OsString::from("part-aa")], "partial-line entries");
    ''',
    'a_rotation_onto_the_input_stops_the_copy': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let lines = subdirectory(dir.path(), "lines");
    let input = lines.join("part-ab");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, lines.join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 1);
    let mut reader = bytes_reader(b"a\nb\nc\n");
    let result = copy_from(&mut writer, &mut reader, 8192);
    assert_error(result, ErrorKind::Other, None, OVERWRITE, "line rotation onto the input");
    ::std::assert_eq!(contents(&lines), files(&[("part-aa", "a\n"), ("part-ab", "input bytes")]),
        "chunk files after the refused line rotation");
    assert_state(&writer, 1, 1, 0, "after the refused line rotation");
    ::std::assert_eq!(writer.filename_iterator.next(), Some(lines.join("part-ac").into_os_string()),
        "next name after the refused line rotation");
    let tail = subdirectory(dir.path(), "tail");
    let tail_input = tail.join("part-ab");
    ::std::fs::write(&tail_input, b"input bytes").unwrap();
    let tail_settings = settings_for(&tail_input, tail.join("part-"), &NO_OPTIONS);
    let mut tail_writer = writer_for(&tail_settings, 1);
    let mut tail_reader = bytes_reader(b"a\nb");
    let tail_result = copy_from(&mut tail_writer, &mut tail_reader, 8192);
    assert_error(tail_result, ErrorKind::Other, None, OVERWRITE, "partial-line rotation onto the input");
    ::std::assert_eq!(contents(&tail), files(&[("part-aa", "a\n"), ("part-ab", "input bytes")]),
        "chunk files after the refused partial-line rotation");
    assert_state(&tail_writer, 1, 0, 0, "after the refused partial-line rotation");
    ::std::assert_eq!(tail_writer.filename_iterator.next(), Some(tail.join("part-ac").into_os_string()),
        "next name after the refused partial-line rotation");
    ''',
    'running_out_of_suffixes_stops_the_copy': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let lines = subdirectory(dir.path(), "lines");
    let settings = settings_for(lines.join("input"), lines.join("part-"), &["--numeric-suffixes=8", "-a", "1"]);
    let mut writer = writer_for(&settings, 1);
    let mut reader = bytes_reader(b"a\nb\nc\n");
    let result = copy_from(&mut writer, &mut reader, 8192);
    assert_error(result, ErrorKind::Other, None, EXHAUSTED, "third line after part-9");
    ::std::assert_eq!(contents(&lines), files(&[("part-8", "a\n"), ("part-9", "b\n")]), "chunk files for whole lines");
    assert_state(&writer, 1, 2, 0, "after running out at a line");
    let tail = subdirectory(dir.path(), "tail");
    let tail_settings = settings_for(tail.join("input"), tail.join("part-"), &["--numeric-suffixes=8", "-a", "1"]);
    let mut tail_writer = writer_for(&tail_settings, 1);
    let mut tail_reader = bytes_reader(b"a\nb\nc");
    let tail_result = copy_from(&mut tail_writer, &mut tail_reader, 8192);
    assert_error(tail_result, ErrorKind::Other, None, EXHAUSTED, "partial line after part-9");
    ::std::assert_eq!(contents(&tail), files(&[("part-8", "a\n"), ("part-9", "b\n")]), "chunk files for a partial line");
    assert_state(&tail_writer, 1, 1, 0, "after running out at a partial line");
    ''',
    'existing_chunk_files_are_truncated_only_when_reached': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::write(dir.path().join("part-aa"), b"stale a").unwrap();
    ::std::fs::write(dir.path().join("part-ab"), b"stale b").unwrap();
    ::std::fs::write(dir.path().join("part-ac"), b"stale c").unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut writer = writer_for(&settings, 1);
    let mut reader = bytes_reader(b"1\n2\n");
    let result = copy_from(&mut writer, &mut reader, 8192);
    ::std::assert!(result.is_ok(), "copy returned {result:?}");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "1\n"), ("part-ab", "2\n"), ("part-ac", "stale c")]),
        "chunk files");
    assert_state(&writer, 1, 1, 0, "after two lines");
    ''',
    'verbose_copy_announces_each_new_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &["--verbose"]);
    let capture = StdoutCapture::start(dir.path());
    let mut writer = writer_for(&settings, 1);
    let mut reader = bytes_reader(b"a\nb\nc");
    let result = copy_from(&mut writer, &mut reader, 8192);
    let printed = capture.finish();
    ::std::assert!(result.is_ok(), "copy returned {result:?}");
    ::std::assert_eq!(String::from_utf8_lossy(&printed), "split-creating-file\n".repeat(3),
        "standard output for part-aa, part-ab and part-ac");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "a\n"), ("part-ab", "b\n"), ("part-ac", "c")]), "chunk files");
    assert_state(&writer, 1, 1, 1, "after a verbose copy");
    ''',
}
