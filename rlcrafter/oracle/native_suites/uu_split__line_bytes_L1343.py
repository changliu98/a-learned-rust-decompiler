"""Supplemental cases for uu_split::line_bytes."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 54433
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::collections::VecDeque;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::libc;

const EXHAUSTED: &str = "split-error-output-file-suffixes-exhausted";
const OVERWRITE: &str = "split-error-would-overwrite-input";
const START_TOO_LARGE: &str = "split-error-numerical-suffix-start-too-large";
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

fn call(settings: &Settings, reader: &mut Box<dyn Read>, chunk_size: usize, io_blksize: usize) -> UResult<()> {
    line_bytes(settings, reader, chunk_size, io_blksize)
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

fn files(expected: &[(&str, &str)]) -> Vec<(String, String)> {
    let mut files: Vec<(String, String)> = expected.iter()
        .map(|(name, bytes)| (name.to_string(), bytes.as_bytes().escape_ascii().to_string())).collect();
    files.sort();
    files
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn subdirectory(dir: &Path, name: &str) -> PathBuf {
    let path = dir.join(name);
    ::std::fs::create_dir(&path).unwrap();
    path
}

fn quoted_error(path: &Path, reason: &str) -> String {
    ::std::format!("{}: {}", path.as_os_str().quote(), reason)
}

fn os_error_text(code: i32) -> String {
    ::uucore::error::strip_errno(&::std::io::Error::from_raw_os_error(code))
}

fn assert_refused(result: UResult<()>, text: &str, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.code(), 1, "{label}: exit code");
    ::std::assert!(!error.usage(), "{label}: usage flag");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

/// Splits `data` into `dir/label/part-*` and checks the chunk files and the consumed input.
fn check_split(dir: &Path, label: &str, options: &[&str], chunk_size: usize, data: &[u8], io_blksize: usize,
               expected: &[(&str, &str)]) {
    let sub = subdirectory(dir, label);
    let settings = settings_for(sub.join("input"), sub.join("part-"), options);
    let mut reader = bytes_reader(data);
    let result = call(&settings, &mut reader, chunk_size, io_blksize);
    ::std::assert!(result.is_ok(), "{label}: line_bytes returned {result:?}");
    ::std::assert_eq!(contents(&sub), files(expected), "{label}: chunk files");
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
    'records_are_packed_up_to_the_byte_limit_for_any_buffer_size': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for io_blksize in [1, 2, 3, 7, 8192] {
        check_split(dir.path(), &::std::format!("buffer-{io_blksize}"), &NO_OPTIONS, 8, b"aa\nbb\ncc\ndd\nee\n", io_blksize,
            &[("part-aa", "aa\nbb\n"), ("part-ab", "cc\ndd\n"), ("part-ac", "ee\n")]);
    }
    ''',
    'records_that_exactly_fill_a_chunk_open_no_extra_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_split(dir.path(), "exact-fill", &NO_OPTIONS, 6, b"aa\nbb\n", 8192, &[("part-aa", "aa\nbb\n")]);
    check_split(dir.path(), "exact-fill-then-more", &NO_OPTIONS, 6, b"aa\nbb\ncc\n", 8192,
        &[("part-aa", "aa\nbb\n"), ("part-ab", "cc\n")]);
    check_split(dir.path(), "one-record-per-chunk", &NO_OPTIONS, 3, b"a\nb\nc\n", 8192,
        &[("part-aa", "a\n"), ("part-ab", "b\n"), ("part-ac", "c\n")]);
    check_split(dir.path(), "terminated-input-of-the-limit", &NO_OPTIONS, 6, b"a\nb\nc\n", 2, &[("part-aa", "a\nb\nc\n")]);
    ''',
    'lines_longer_than_the_limit_are_cut_at_the_limit': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_split(dir.path(), "long-line", &NO_OPTIONS, 4, b"abcdefghij\n", 8192,
        &[("part-aa", "abcd"), ("part-ab", "efgh"), ("part-ac", "ij\n")]);
    check_split(dir.path(), "long-line-after-a-short-one", &NO_OPTIONS, 4, b"a\nbcdefgh\n", 3,
        &[("part-aa", "a\n"), ("part-ab", "bcde"), ("part-ac", "fgh\n")]);
    check_split(dir.path(), "one-byte-chunks", &NO_OPTIONS, 1, b"ab\nc\n", 8192,
        &[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "\n"), ("part-ad", "c"), ("part-ae", "\n")]);
    check_split(dir.path(), "unterminated-long-line", &NO_OPTIONS, 3, b"abcdef", 8192, &[("part-aa", "abc"), ("part-ab", "def")]);
    check_split(dir.path(), "unterminated-long-line-after-a-short-one", &NO_OPTIONS, 3, b"x\nabcde", 8192,
        &[("part-aa", "x\n"), ("part-ab", "abc"), ("part-ac", "de")]);
    ''',
    'a_final_unterminated_line_that_would_fill_a_started_chunk_moves_on': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_split(dir.path(), "fills-the-rest", &NO_OPTIONS, 4, b"a\ncd", 8192, &[("part-aa", "a\n"), ("part-ab", "cd")]);
    check_split(dir.path(), "terminated-fills-the-rest", &NO_OPTIONS, 4, b"a\nc\n", 8192, &[("part-aa", "a\nc\n")]);
    check_split(dir.path(), "shorter-than-the-rest", &NO_OPTIONS, 4, b"a\nc", 8192, &[("part-aa", "a\nc")]);
    check_split(dir.path(), "fills-a-fresh-chunk", &NO_OPTIONS, 2, b"ab", 8192, &[("part-aa", "ab")]);
    check_split(dir.path(), "fills-the-last-byte", &NO_OPTIONS, 4, b"xy\nz", 8192, &[("part-aa", "xy\n"), ("part-ab", "z")]);
    check_split(dir.path(), "input-of-the-limit", &NO_OPTIONS, 5, b"a\nb\nc", 8192, &[("part-aa", "a\nb\n"), ("part-ab", "c")]);
    check_split(dir.path(), "unlimited", &NO_OPTIONS, usize::MAX, b"a\nb\nc", 8192, &[("part-aa", "a\nb\nc")]);
    ''',
    'the_configured_separator_ends_records': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_split(dir.path(), "semicolon", &["-t", ";"], 5, b"a;b;cc;dd\n;", 8192,
        &[("part-aa", "a;b;"), ("part-ab", "cc;"), ("part-ac", "dd\n;")]);
    check_split(dir.path(), "semicolon-unterminated", &["-t", ";"], 4, b"a;cd", 8192, &[("part-aa", "a;"), ("part-ab", "cd")]);
    check_split(dir.path(), "newline-is-data", &["-t", ";"], 4, b"a;c\n", 8192, &[("part-aa", "a;"), ("part-ab", "c\n")]);
    check_split(dir.path(), "nul", &["-t", "\\0"], 3, b"ab\0cd\0", 8192, &[("part-aa", "ab\0"), ("part-ab", "cd\0")]);
    ''',
    'empty_input_and_a_zero_buffer_leave_one_empty_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_split(dir.path(), "empty", &NO_OPTIONS, 4, b"", 8192, &[("part-aa", "")]);
    let zero = subdirectory(dir.path(), "zero-buffer");
    let settings = settings_for(zero.join("input"), zero.join("part-"), &NO_OPTIONS);
    let mut reader = bytes_reader(b"ab\ncd\n");
    let result = call(&settings, &mut reader, 4, 0);
    ::std::assert!(result.is_ok(), "zero buffer: line_bytes returned {result:?}");
    ::std::assert_eq!(contents(&zero), files(&[("part-aa", "")]), "zero buffer: chunk files");
    ::std::assert_eq!(rest(&mut reader), b"ab\ncd\n", "zero buffer: unread input");
    ''',
    'existing_chunk_files_are_truncated_only_when_reached': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::write(dir.path().join("part-aa"), b"stale a").unwrap();
    ::std::fs::write(dir.path().join("part-ab"), b"stale b").unwrap();
    ::std::fs::write(dir.path().join("part-ac"), b"stale c").unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut reader = bytes_reader(b"one\ntwo\n");
    let result = call(&settings, &mut reader, 4, 8192);
    ::std::assert!(result.is_ok(), "line_bytes returned {result:?}");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "one\n"), ("part-ab", "two\n"), ("part-ac", "stale c")]),
        "chunk files");
    ''',
    'interrupted_reads_are_retried_and_other_read_errors_returned': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let retried = subdirectory(dir.path(), "retried");
    let settings = settings_for(retried.join("input"), retried.join("part-"), &NO_OPTIONS);
    let mut reader = scripted(::std::vec![Err(::std::io::Error::new(ErrorKind::Interrupted, "interrupted read")),
        Ok(b"ab\n".to_vec()), Err(::std::io::Error::new(ErrorKind::Interrupted, "interrupted read")), Ok(b"cd\n".to_vec())]);
    let result = call(&settings, &mut reader, 3, 8192);
    ::std::assert!(result.is_ok(), "interrupted reads: line_bytes returned {result:?}");
    ::std::assert_eq!(contents(&retried), files(&[("part-aa", "ab\n"), ("part-ab", "cd\n")]), "chunk files after interrupted reads");
    let failing = subdirectory(dir.path(), "failing");
    let failing_settings = settings_for(failing.join("input"), failing.join("part-"), &NO_OPTIONS);
    let mut failing_reader = scripted(::std::vec![Ok(b"ab\nc".to_vec()), Err(::std::io::Error::other("read failed")),
        Ok(b"d\n".to_vec())]);
    let failing_result = call(&failing_settings, &mut failing_reader, 8, 8192);
    assert_refused(failing_result, "read failed", "read error after ab\\nc");
    ::std::assert_eq!(contents(&failing), files(&[("part-aa", "ab\n")]), "chunk files after the read error");
    ::std::assert_eq!(rest(&mut failing_reader), b"d\n", "input after the read error");
    let os = subdirectory(dir.path(), "os-error");
    let os_settings = settings_for(os.join("input"), os.join("part-"), &NO_OPTIONS);
    let mut os_reader = scripted(::std::vec![Err(::std::io::Error::from_raw_os_error(libc::EIO))]);
    let os_result = call(&os_settings, &mut os_reader, 8, 8192);
    assert_refused(os_result, &os_error_text(libc::EIO), "EIO on the first read");
    ::std::assert_eq!(contents(&os), files(&[("part-aa", "")]), "chunk files after EIO");
    ''',
    'write_errors_are_returned': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::os::unix::fs::symlink("/dev/full", dir.path().join("part-aa")).unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut reader = bytes_reader(b"ab\ncd\n");
    let result = call(&settings, &mut reader, 4, 8192);
    assert_refused(result, &os_error_text(libc::ENOSPC), "record written to /dev/full");
    ::std::assert_eq!(listing(dir.path()), ::std::vec![OsString::from("part-aa")], "directory entries");
    ::std::assert_eq!(::std::fs::read_link(dir.path().join("part-aa")).unwrap(), Path::new("/dev/full"), "link text");
    ''',
    'output_naming_errors_stop_the_split': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let large = subdirectory(dir.path(), "large");
    let large_settings = settings_for(large.join("input"), large.join("part-"), &["--numeric-suffixes=100", "-a", "2"]);
    let mut large_reader = bytes_reader(b"ab\n");
    let large_result = call(&large_settings, &mut large_reader, 4, 8192);
    assert_refused(large_result, START_TOO_LARGE, "suffix start 100 in two digits");
    ::std::assert_eq!(listing(&large), Vec::<OsString>::new(), "entries for the refused suffix start");
    ::std::assert_eq!(rest(&mut large_reader), b"ab\n", "input after the refused suffix start");
    let short = subdirectory(dir.path(), "short");
    let short_settings = settings_for(short.join("input"), short.join("part-"), &["--numeric-suffixes=8", "-a", "1"]);
    let mut short_reader = bytes_reader(b"ab\ncd\nef\n");
    let short_result = call(&short_settings, &mut short_reader, 2, 8192);
    assert_refused(short_result, EXHAUSTED, "third file after part-9");
    ::std::assert_eq!(contents(&short), files(&[("part-8", "ab"), ("part-9", "\n")]), "chunk files before running out");
    let same = subdirectory(dir.path(), "same");
    let input = same.join("part-ab");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let same_settings = settings_for(&input, same.join("part-"), &NO_OPTIONS);
    let mut same_reader = bytes_reader(b"ab\ncd\nef\n");
    let same_result = call(&same_settings, &mut same_reader, 3, 4);
    assert_refused(same_result, OVERWRITE, "second file is the input");
    ::std::assert_eq!(contents(&same), files(&[("part-aa", "ab\n"), ("part-ab", "input bytes")]),
        "chunk files before the refused file");
    ::std::assert_eq!(rest(&mut same_reader), b"\n", "input left beyond two 4-byte buffers");
    let missing_settings = settings_for(dir.path().join("input"), dir.path().join("missing").join("part-"), &NO_OPTIONS);
    let mut missing_reader = bytes_reader(b"ab\n");
    let missing_result = call(&missing_settings, &mut missing_reader, 4, 8192);
    assert_refused(missing_result, &quoted_error(&dir.path().join("missing").join("part-aa"), "No such file or directory"),
        "first file in a missing directory");
    ::std::assert_eq!(rest(&mut missing_reader), b"ab\n", "input after the first file failed");
    ''',
    'verbose_announces_each_file_before_opening_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = subdirectory(dir.path(), "plain");
    let short = subdirectory(dir.path(), "short");
    let plain_settings = settings_for(plain.join("input"), plain.join("part-"), &["--verbose"]);
    let short_settings = settings_for(short.join("input"), short.join("part-"), &["--verbose", "--numeric-suffixes=8", "-a", "1"]);
    let mut plain_reader = bytes_reader(b"ab\ncd\n");
    let mut short_reader = bytes_reader(b"ab\ncd\n");
    let capture = StdoutCapture::start(dir.path());
    let plain_result = call(&plain_settings, &mut plain_reader, 2, 8192);
    let plain_printed = capture.finish();
    let capture = StdoutCapture::start(dir.path());
    let short_result = call(&short_settings, &mut short_reader, 2, 8192);
    let short_printed = capture.finish();
    ::std::assert!(plain_result.is_ok(), "verbose split returned {plain_result:?}");
    ::std::assert_eq!(String::from_utf8_lossy(&plain_printed), "split-creating-file\n".repeat(4),
        "standard output for part-aa to part-ad");
    ::std::assert_eq!(contents(&plain), files(&[("part-aa", "ab"), ("part-ab", "\n"), ("part-ac", "cd"), ("part-ad", "\n")]),
        "verbose chunk files");
    assert_refused(short_result, EXHAUSTED, "verbose third file after part-9");
    ::std::assert_eq!(String::from_utf8_lossy(&short_printed), "split-creating-file\n".repeat(2),
        "standard output for part-8 and part-9");
    ::std::assert_eq!(contents(&short), files(&[("part-8", "ab"), ("part-9", "\n")]), "verbose chunk files before running out");
    ''',
    'without_verbose_nothing_is_printed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut reader = bytes_reader(b"abc\ndef\n");
    let capture = StdoutCapture::start(dir.path());
    let result = call(&settings, &mut reader, 4, 8192);
    let printed = capture.finish();
    ::std::assert!(result.is_ok(), "line_bytes returned {result:?}");
    ::std::assert_eq!(printed, b"", "standard output");
    ::std::assert_eq!(contents(dir.path()), files(&[("part-aa", "abc\n"), ("part-ab", "def\n")]), "chunk files");
    ''',
}
