"""Supplemental cases for uu_split::n_chunks_by_byte."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 39136
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::collections::VecDeque;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

const EXHAUSTED: &str = "split-error-output-file-suffixes-exhausted";
const OVERWRITE: &str = "split-error-would-overwrite-input";
const START_TOO_LARGE: &str = "split-error-numerical-suffix-start-too-large";
const UNKNOWN_INPUT_SIZE: &str = "split-error-cannot-determine-input-size";
const UNKNOWN_FILE_SIZE: &str = "split-error-cannot-determine-file-size";
const READ_FAILED: &str = "split-error-cannot-read-from-input";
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

fn call(settings: &Settings, reader: &mut Box<dyn Read>, num_chunks: u64, kth_chunk: Option<u64>) -> UResult<()> {
    n_chunks_by_byte(settings, reader, num_chunks, kth_chunk)
}

fn bytes_reader(bytes: &[u8]) -> Box<dyn Read> {
    Box::new(::std::io::Cursor::new(bytes.to_vec()))
}

fn file_reader(path: &Path) -> Box<dyn Read> {
    Box::new(File::open(path).unwrap())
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

/// Splits the file `dir/label.in` holding `data` into `dir/label/part-*` and checks the chunk files.
fn check_chunks(dir: &Path, label: &str, options: &[&str], data: &[u8], num_chunks: u64, expected: &[(&str, &str)]) {
    let input = dir.join(::std::format!("{label}.in"));
    ::std::fs::write(&input, data).unwrap();
    let sub = subdirectory(dir, label);
    let settings = settings_for(&input, sub.join("part-"), options);
    let mut reader = file_reader(&input);
    let result = call(&settings, &mut reader, num_chunks, None);
    ::std::assert!(result.is_ok(), "{label}: n_chunks_by_byte returned {result:?}");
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

/// The result and standard output of one call with descriptor 1 on a file in `dir`.
fn captured(dir: &Path, settings: &Settings, reader: &mut Box<dyn Read>, num_chunks: u64, kth_chunk: Option<u64>)
    -> (UResult<()>, String) {
    let capture = StdoutCapture::start(dir);
    let result = call(settings, reader, num_chunks, kth_chunk);
    let printed = capture.finish();
    (result, printed.escape_ascii().to_string())
}
'''
CASES = {
    'bytes_are_divided_with_the_extra_bytes_in_the_first_chunks': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_chunks(dir.path(), "one", &["-n", "1"], b"abcdefghij", 1, &[("part-aa", "abcdefghij")]);
    check_chunks(dir.path(), "two", &["-n", "2"], b"abcdefghij", 2, &[("part-aa", "abcde"), ("part-ab", "fghij")]);
    check_chunks(dir.path(), "three", &["-n", "3"], b"abcdefghij", 3,
        &[("part-aa", "abcd"), ("part-ab", "efg"), ("part-ac", "hij")]);
    check_chunks(dir.path(), "four", &["-n", "4"], b"abcdefghij", 4,
        &[("part-aa", "abc"), ("part-ab", "def"), ("part-ac", "gh"), ("part-ad", "ij")]);
    check_chunks(dir.path(), "ten", &["-n", "10"], b"abcdefghij", 10,
        &[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "c"), ("part-ad", "d"), ("part-ae", "e"),
          ("part-af", "f"), ("part-ag", "g"), ("part-ah", "h"), ("part-ai", "i"), ("part-aj", "j")]);
    ''',
    'more_chunks_than_bytes_leave_empty_files_unless_elided': r'''
    let dir = ::tempfile::tempdir().unwrap();
    check_chunks(dir.path(), "five-of-three", &["-n", "5"], b"abc", 5,
        &[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "c"), ("part-ad", ""), ("part-ae", "")]);
    check_chunks(dir.path(), "five-of-three-elided", &["-e", "-n", "5"], b"abc", 5,
        &[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "c")]);
    check_chunks(dir.path(), "empty", &["-n", "3"], b"", 3, &[("part-aa", ""), ("part-ab", ""), ("part-ac", "")]);
    check_chunks(dir.path(), "empty-elided", &["-e", "-n", "3"], b"", 3, &[]);
    ''',
    'the_kth_chunk_goes_to_standard_output_only': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"abcdefghij").unwrap();
    let out = subdirectory(dir.path(), "out");
    let mut printed = Vec::new();
    for kth in 1..=4 {
        let range = ::std::format!("{kth}/4");
        let settings = settings_for(&input, out.join("part-"), &["-n", range.as_str()]);
        let mut reader = file_reader(&input);
        let (result, output) = captured(dir.path(), &settings, &mut reader, 4, Some(kth));
        ::std::assert!(result.is_ok(), "chunk {kth} of 4: n_chunks_by_byte returned {result:?}");
        printed.push(output);
    }
    ::std::assert_eq!(printed, ["abc", "def", "gh", "ij"], "standard output for chunks 1 to 4 of 4");
    ::std::assert_eq!(listing(&out), Vec::<OsString>::new(), "chunk files");
    ''',
    'kth_chunks_past_the_input_print_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"abc").unwrap();
    let empty = dir.path().join("empty");
    ::std::fs::write(&empty, b"").unwrap();
    let out = subdirectory(dir.path(), "out");
    let scenarios: [(&[&str], &Path, u64, u64, &str); 5] = [
        (&["-n", "3/5"], &input, 5, 3, "c"),
        (&["-n", "4/5"], &input, 5, 4, ""),
        (&["-n", "5/5"], &input, 5, 5, ""),
        (&["-e", "-n", "2/5"], &input, 5, 2, "b"),
        (&["-n", "1/3"], &empty, 3, 1, ""),
    ];
    for (options, path, num_chunks, kth, expected) in scenarios {
        let settings = settings_for(path, out.join("part-"), options);
        let mut reader = file_reader(path);
        let (result, output) = captured(dir.path(), &settings, &mut reader, num_chunks, Some(kth));
        let label = options.join(" ");
        ::std::assert!(result.is_ok(), "{label}: n_chunks_by_byte returned {result:?}");
        ::std::assert_eq!(output, expected, "{label}: standard output");
    }
    ::std::assert_eq!(listing(&out), Vec::<OsString>::new(), "chunk files");
    ''',
    'the_input_path_gives_the_size_once_the_read_limit_is_reached': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let ten = dir.path().join("ten");
    ::std::fs::write(&ten, b"0123456789").unwrap();
    let six = dir.path().join("six");
    ::std::fs::write(&six, b"uvwxyz").unwrap();
    let three = dir.path().join("three");
    ::std::fs::write(&three, b"xyz").unwrap();
    let scenarios: [(&str, &Path, &[u8], u64, &[(&str, &str)], &str); 5] = [
        ("file-larger-than-the-limit", &ten, b"0123456789", 3, &[("part-aa", "0123"), ("part-ab", "456"), ("part-ac", "789")], ""),
        ("reader-longer-than-the-path", &six, b"abcdefghijklmnop", 2, &[("part-aa", "abc"), ("part-ab", "def")], "ghijklmnop"),
        ("reader-shorter-than-the-path", &ten, b"abcdef", 2, &[("part-aa", "abcde"), ("part-ab", "f")], ""),
        ("reader-of-the-limit", &ten, b"abcd", 3, &[("part-aa", "abcd"), ("part-ab", ""), ("part-ac", "")], ""),
        ("reader-below-the-limit", &three, b"abc", 3, &[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "c")], ""),
    ];
    for (label, path, data, num_chunks, expected, unread) in scenarios {
        let sub = subdirectory(dir.path(), label);
        let chunks = num_chunks.to_string();
        let settings = settings_for(path, sub.join("part-"), &["--io-blksize=4", "-n", chunks.as_str()]);
        let mut reader = bytes_reader(data);
        let result = call(&settings, &mut reader, num_chunks, None);
        ::std::assert!(result.is_ok(), "{label}: n_chunks_by_byte returned {result:?}");
        ::std::assert_eq!(contents(&sub), files(expected), "{label}: chunk files");
        ::std::assert_eq!(rest(&mut reader).escape_ascii().to_string(), unread, "{label}: unread input");
    }
    ''',
    'standard_input_beyond_the_read_limit_has_no_size': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let full = subdirectory(dir.path(), "full");
    let full_settings = settings_for("-", full.join("part-"), &["--io-blksize=4", "-n", "2"]);
    let mut full_reader = bytes_reader(b"abcd");
    let full_result = call(&full_settings, &mut full_reader, 2, None);
    assert_refused(full_result, UNKNOWN_INPUT_SIZE, "standard input of 4 bytes with a 4-byte limit");
    ::std::assert_eq!(listing(&full), Vec::<OsString>::new(), "entries after the refused size");
    let kth = subdirectory(dir.path(), "kth");
    let kth_settings = settings_for("-", kth.join("part-"), &["--io-blksize=4", "-n", "1/2"]);
    let mut kth_reader = bytes_reader(b"abcdefgh");
    let (kth_result, kth_printed) = captured(dir.path(), &kth_settings, &mut kth_reader, 2, Some(1));
    assert_refused(kth_result, UNKNOWN_INPUT_SIZE, "chunk 1 of 2 from standard input beyond the limit");
    ::std::assert_eq!(kth_printed, "", "standard output after the refused size");
    ::std::assert_eq!(rest(&mut kth_reader), b"efgh", "input after the refused size");
    let short = subdirectory(dir.path(), "short");
    let short_settings = settings_for("-", short.join("part-"), &["--io-blksize=4", "-n", "3"]);
    let mut short_reader = bytes_reader(b"abc");
    let short_result = call(&short_settings, &mut short_reader, 3, None);
    ::std::assert!(short_result.is_ok(), "standard input below the limit: n_chunks_by_byte returned {short_result:?}");
    ::std::assert_eq!(contents(&short), files(&[("part-aa", "a"), ("part-ab", "b"), ("part-ac", "c")]),
        "chunk files from standard input below the limit");
    ''',
    'an_input_path_without_a_usable_size_is_refused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let missing = subdirectory(dir.path(), "missing");
    let missing_settings = settings_for(dir.path().join("no-such-input"), missing.join("part-"), &["--io-blksize=4", "-n", "2"]);
    let mut missing_reader = bytes_reader(b"abcdef");
    let missing_result = call(&missing_settings, &mut missing_reader, 2, None);
    assert_refused(missing_result, "No such file or directory", "missing input path beyond the limit");
    ::std::assert_eq!(listing(&missing), Vec::<OsString>::new(), "entries after the missing input path");
    ::std::assert_eq!(rest(&mut missing_reader), b"ef", "input after the missing input path");
    let null = subdirectory(dir.path(), "null");
    let null_settings = settings_for("/dev/null", null.join("part-"), &["--io-blksize=4", "-n", "2"]);
    let mut null_reader = bytes_reader(b"abcdef");
    let null_result = call(&null_settings, &mut null_reader, 2, None);
    assert_refused(null_result, UNKNOWN_FILE_SIZE, "/dev/null as the input path beyond the limit");
    ::std::assert_eq!(listing(&null), Vec::<OsString>::new(), "entries after /dev/null");
    ''',
    'read_failures_are_reported_by_phase': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let ten = dir.path().join("ten");
    ::std::fs::write(&ten, b"0123456789").unwrap();
    let chunked = subdirectory(dir.path(), "chunked");
    let chunked_settings = settings_for(&ten, chunked.join("part-"), &["--io-blksize=4", "-n", "2"]);
    let mut chunked_reader = scripted(::std::vec![Ok(b"abcd".to_vec()), Err(::std::io::Error::other("read failed"))]);
    let chunked_result = call(&chunked_settings, &mut chunked_reader, 2, None);
    assert_refused(chunked_result, READ_FAILED, "read error inside the first chunk");
    ::std::assert_eq!(contents(&chunked), files(&[("part-aa", ""), ("part-ab", "")]), "chunk files after the read error");
    let kth = subdirectory(dir.path(), "kth");
    let kth_settings = settings_for(&ten, kth.join("part-"), &["--io-blksize=4", "-n", "2/2"]);
    let mut kth_reader = scripted(::std::vec![Ok(b"abcd".to_vec()), Err(::std::io::Error::other("read failed"))]);
    let (kth_result, kth_printed) = captured(dir.path(), &kth_settings, &mut kth_reader, 2, Some(2));
    assert_refused(kth_result, READ_FAILED, "read error before chunk 2 of 2");
    ::std::assert_eq!(kth_printed, "", "standard output after the read error");
    ::std::assert_eq!(listing(&kth), Vec::<OsString>::new(), "entries for chunk 2 of 2");
    let early = subdirectory(dir.path(), "early");
    let early_settings = settings_for(&ten, early.join("part-"), &["-n", "2"]);
    let mut early_reader = scripted(::std::vec![Err(::std::io::Error::other("early failure")), Ok(b"ab".to_vec())]);
    let early_result = call(&early_settings, &mut early_reader, 2, None);
    assert_refused(early_result, "early failure", "read error while sizing the input");
    ::std::assert_eq!(listing(&early), Vec::<OsString>::new(), "entries after the sizing read error");
    ::std::assert_eq!(rest(&mut early_reader), b"ab", "input after the sizing read error");
    let retried = subdirectory(dir.path(), "retried");
    let retried_settings = settings_for(dir.path().join("no-such-input"), retried.join("part-"), &["-n", "2"]);
    let mut retried_reader = scripted(::std::vec![Err(::std::io::Error::new(ErrorKind::Interrupted, "interrupted read")),
        Ok(b"xy".to_vec())]);
    let retried_result = call(&retried_settings, &mut retried_reader, 2, None);
    ::std::assert!(retried_result.is_ok(), "interrupted sizing read: n_chunks_by_byte returned {retried_result:?}");
    ::std::assert_eq!(contents(&retried), files(&[("part-aa", "x"), ("part-ab", "y")]), "chunk files after an interrupted read");
    ''',
    'output_errors_stop_the_split': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"abcd").unwrap();
    let large = subdirectory(dir.path(), "large");
    let large_settings = settings_for(&input, large.join("part-"), &["--numeric-suffixes=100", "-a", "2"]);
    let mut large_reader = file_reader(&input);
    let large_result = call(&large_settings, &mut large_reader, 2, None);
    assert_refused(large_result, START_TOO_LARGE, "suffix start 100 in two digits");
    ::std::assert_eq!(listing(&large), Vec::<OsString>::new(), "entries for the refused suffix start");
    let short = subdirectory(dir.path(), "short");
    let short_settings = settings_for(&input, short.join("part-"), &["--numeric-suffixes=8", "-a", "1"]);
    let mut short_reader = file_reader(&input);
    let short_result = call(&short_settings, &mut short_reader, 3, None);
    assert_refused(short_result, EXHAUSTED, "third chunk after part-9");
    ::std::assert_eq!(contents(&short), files(&[("part-8", ""), ("part-9", "")]), "chunk files before running out");
    let same = subdirectory(dir.path(), "same");
    let same_input = same.join("part-ab");
    ::std::fs::write(&same_input, b"abcdef").unwrap();
    let same_settings = settings_for(&same_input, same.join("part-"), &["-n", "3"]);
    let mut same_reader = file_reader(&same_input);
    let same_result = call(&same_settings, &mut same_reader, 3, None);
    assert_refused(same_result, OVERWRITE, "second chunk is the input");
    ::std::assert_eq!(contents(&same), files(&[("part-aa", "ab"), ("part-ab", "abcdef"), ("part-ac", "")]),
        "chunk files around the input");
    let full = subdirectory(dir.path(), "full");
    ::std::os::unix::fs::symlink("/dev/full", full.join("part-aa")).unwrap();
    let full_settings = settings_for(&input, full.join("part-"), &["-n", "2"]);
    let mut full_reader = file_reader(&input);
    let full_result = call(&full_settings, &mut full_reader, 2, None);
    assert_refused(full_result, &os_error_text(libc::ENOSPC), "first chunk written to /dev/full");
    ::std::assert_eq!(listing(&full), ::std::vec![OsString::from("part-aa"), OsString::from("part-ab")], "entries with /dev/full");
    ::std::assert_eq!(::std::fs::read(full.join("part-ab")).unwrap(), b"", "part-ab bytes");
    ::std::assert_eq!(::std::fs::read_link(full.join("part-aa")).unwrap(), Path::new("/dev/full"), "link text");
    ''',
    'existing_files_are_truncated_and_extra_ones_kept': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"abcd").unwrap();
    let out = subdirectory(dir.path(), "out");
    for (name, bytes) in [("part-aa", "stale a"), ("part-ab", "stale b"), ("part-ac", "stale c"), ("part-ad", "stale d")] {
        ::std::fs::write(out.join(name), bytes).unwrap();
    }
    let settings = settings_for(&input, out.join("part-"), &["-n", "2"]);
    let mut reader = file_reader(&input);
    let result = call(&settings, &mut reader, 2, None);
    ::std::assert!(result.is_ok(), "n_chunks_by_byte returned {result:?}");
    ::std::assert_eq!(contents(&out),
        files(&[("part-aa", "ab"), ("part-ab", "cd"), ("part-ac", "stale c"), ("part-ad", "stale d")]), "chunk files");
    ''',
    'zero_chunks_write_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let out = subdirectory(dir.path(), "out");
    let settings = settings_for(dir.path().join("no-such-input"), out.join("part-"), &NO_OPTIONS);
    let mut reader = bytes_reader(b"abc");
    let result = call(&settings, &mut reader, 0, None);
    let mut kth_reader = bytes_reader(b"abc");
    let (kth_result, kth_printed) = captured(dir.path(), &settings, &mut kth_reader, 0, Some(1));
    ::std::assert!(result.is_ok(), "zero chunks: n_chunks_by_byte returned {result:?}");
    ::std::assert!(kth_result.is_ok(), "chunk 1 of zero: n_chunks_by_byte returned {kth_result:?}");
    ::std::assert_eq!(kth_printed, "", "standard output for chunk 1 of zero");
    ::std::assert_eq!(listing(&out), Vec::<OsString>::new(), "chunk files");
    ::std::assert_eq!(rest(&mut reader), b"", "input after zero chunks");
    ''',
    'chunk_files_are_created_without_announcements': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"abcdef").unwrap();
    let out = subdirectory(dir.path(), "out");
    let settings = settings_for(&input, out.join("part-"), &["--verbose", "-n", "3"]);
    let mut reader = file_reader(&input);
    let (result, printed) = captured(dir.path(), &settings, &mut reader, 3, None);
    ::std::assert!(result.is_ok(), "n_chunks_by_byte returned {result:?}");
    ::std::assert!(settings.verbose, "--verbose parsed");
    ::std::assert_eq!(printed, "", "standard output");
    ::std::assert_eq!(contents(&out), files(&[("part-aa", "ab"), ("part-ab", "cd"), ("part-ac", "ef")]), "chunk files");
    ''',
}
