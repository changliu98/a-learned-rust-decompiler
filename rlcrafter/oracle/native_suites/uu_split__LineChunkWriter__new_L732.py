"""Supplemental cases for uu_split::LineChunkWriter::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 29357
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::fs::{MetadataExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::libc;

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

fn call(chunk_size: u64, settings: &Settings) -> UResult<LineChunkWriter<'_>> {
    LineChunkWriter::new(chunk_size, settings)
}

fn created<'s>(result: UResult<LineChunkWriter<'s>>, label: &str) -> LineChunkWriter<'s> {
    match result {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

fn assert_refused(result: UResult<LineChunkWriter<'_>>, text: &str, label: &str) {
    let error = match result {
        Ok(_) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.code(), 1, "{label}: exit code");
    ::std::assert!(!error.usage(), "{label}: usage flag");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

fn file_of<'w>(writer: &'w LineChunkWriter<'_>, label: &str) -> &'w File {
    match &writer.inner {
        Writer::File(file) => file,
        Writer::Filter(_) => ::std::panic!("{label}: a filter writer"),
    }
}

/// The counters, settings reference and first file of a fresh writer.
fn assert_fresh(writer: &LineChunkWriter<'_>, settings: &Settings, chunk_size: u64, first: &Path, label: &str) {
    ::std::assert_eq!(writer.chunk_size, chunk_size, "{label}: chunk_size");
    ::std::assert_eq!(writer.num_lines_remaining_in_current_chunk, chunk_size,
        "{label}: num_lines_remaining_in_current_chunk");
    ::std::assert_eq!(writer.num_chunks_written, 0, "{label}: num_chunks_written");
    ::std::assert!(::std::ptr::eq(writer.settings, settings), "{label}: settings reference");
    ::std::assert_eq!(file_identity(file_of(writer, label)), identity(first), "{label}: first file handle identity");
    ::std::assert_eq!(::std::fs::metadata(first).unwrap().len(), 0, "{label}: first file length");
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn entries<S: AsRef<OsStr>>(names: &[S]) -> Vec<OsString> {
    let mut names: Vec<OsString> = names.iter().map(|name| name.as_ref().to_os_string()).collect();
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

/// Puts `fd` on descriptor 0 until dropped.
struct StdinGuard(i32);

impl StdinGuard {
    fn set(fd: i32) -> Self {
        let saved = unsafe { libc::dup(0) };
        ::std::assert!(saved >= 0, "dup(0)");
        ::std::assert_eq!(unsafe { libc::dup2(fd, 0) }, 0, "dup2 onto descriptor 0");
        Self(saved)
    }
}

impl Drop for StdinGuard {
    fn drop(&mut self) {
        unsafe {
            libc::dup2(self.0, 0);
            libc::close(self.0);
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
    'a_new_writer_holds_a_full_first_chunk_for_any_chunk_size': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for chunk_size in [3, 0, 1, 1000, u64::MAX] {
        let sub = subdirectory(dir.path(), &::std::format!("chunk-{chunk_size}"));
        let settings = settings_for(sub.join("input"), sub.join("part-"), &NO_OPTIONS);
        let result = call(chunk_size, &settings);
        let label = ::std::format!("chunk size {chunk_size}");
        let mut writer = created(result, &label);
        assert_fresh(&writer, &settings, chunk_size, &sub.join("part-aa"), &label);
        ::std::assert_eq!(listing(&sub), entries(&["part-aa"]), "{label}: entries");
        writer.inner.write_all(b"through the inner writer").unwrap();
        writer.inner.flush().unwrap();
        ::std::assert_eq!(::std::fs::read(sub.join("part-aa")).unwrap(), b"through the inner writer",
            "{label}: part-aa bytes");
        ::std::assert_eq!(writer.filename_iterator.next(), Some(sub.join("part-ab").into_os_string()),
            "{label}: next name");
        ::std::assert_eq!(writer.filename_iterator.next(), Some(sub.join("part-ac").into_os_string()),
            "{label}: name after that");
    }
    ''',
    'an_existing_first_file_is_truncated_in_place_and_later_names_are_untouched': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let first = dir.path().join("part-aa");
    let second = dir.path().join("part-ab");
    let sibling = dir.path().join("sibling");
    ::std::fs::write(&first, b"stale first chunk").unwrap();
    ::std::fs::set_permissions(&first, ::std::fs::Permissions::from_mode(0o640)).unwrap();
    ::std::fs::hard_link(&first, &sibling).unwrap();
    ::std::fs::write(&second, b"stale second chunk").unwrap();
    let before = identity(&first);
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let result = call(2, &settings);
    let mut writer = created(result, "existing part-aa");
    assert_fresh(&writer, &settings, 2, &first, "existing part-aa");
    ::std::assert_eq!(identity(&first), before, "part-aa identity");
    ::std::assert_eq!(::std::fs::metadata(&first).unwrap().permissions().mode() & 0o7777, 0o640, "part-aa mode");
    ::std::assert_eq!(::std::fs::metadata(&sibling).unwrap().len(), 0, "hard-link sibling length");
    ::std::assert_eq!(::std::fs::read(&second).unwrap(), b"stale second chunk", "part-ab bytes");
    writer.inner.write_all(b"new").unwrap();
    ::std::assert_eq!(::std::fs::read(&sibling).unwrap(), b"new", "bytes seen through the sibling");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab", "sibling"]), "directory entries");
    ''',
    'the_suffix_options_name_the_first_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let scenarios: [(&str, &[&str], &str, Option<&str>); 6] = [
        ("decimal", &["-d"], "part-00", Some("part-01")),
        ("decimal-from-7", &["--numeric-suffixes=7", "-a", "3", "--additional-suffix=.txt"], "part-007.txt", Some("part-008.txt")),
        ("alphabetic-4", &["-a", "4"], "part-aaaa", Some("part-aaab")),
        ("hexadecimal-from-fe", &["--hex-suffixes=fe", "-a", "2"], "part-fe", Some("part-ff")),
        ("last-decimal-name", &["--numeric-suffixes=9", "-a", "1"], "part-9", None),
        ("additional-suffix", &["--additional-suffix=-tail"], "part-aa-tail", Some("part-ab-tail")),
    ];
    for (label, options, first, next) in scenarios {
        let sub = subdirectory(dir.path(), label);
        let settings = settings_for(sub.join("input"), sub.join("part-"), options);
        let result = call(4, &settings);
        let mut writer = created(result, label);
        assert_fresh(&writer, &settings, 4, &sub.join(first), label);
        ::std::assert_eq!(listing(&sub), entries(&[first]), "{label}: entries");
        ::std::assert_eq!(writer.filename_iterator.next(), next.map(|name| sub.join(name).into_os_string()),
            "{label}: next name");
    }
    ''',
    'a_suffix_start_too_large_for_its_length_is_refused_before_any_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let decimal = settings_for(dir.path().join("input"), dir.path().join("part-"), &["--numeric-suffixes=100", "-a", "2"]);
    let hexadecimal = settings_for(dir.path().join("input"), dir.path().join("part-"), &["--hex-suffixes=100", "-a", "2"]);
    let single = settings_for(dir.path().join("input"), dir.path().join("part-"), &["--numeric-suffixes=10", "-a", "1"]);
    let decimal_result = call(5, &decimal);
    let hexadecimal_result = call(5, &hexadecimal);
    let single_result = call(5, &single);
    assert_refused(decimal_result, START_TOO_LARGE, "decimal start 100 in two digits");
    assert_refused(hexadecimal_result, START_TOO_LARGE, "hexadecimal start 0x100 in two digits");
    assert_refused(single_result, START_TOO_LARGE, "decimal start 10 in one digit");
    ::std::assert_eq!(listing(dir.path()), Vec::<OsString>::new(), "directory entries");
    let boundary = settings_for(dir.path().join("input"), dir.path().join("part-"), &["--numeric-suffixes=99", "-a", "2"]);
    let writer = created(call(5, &boundary), "decimal start 99 in two digits");
    assert_fresh(&writer, &boundary, 5, &dir.path().join("part-99"), "decimal start 99 in two digits");
    ''',
    'a_first_name_that_is_the_input_is_refused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let same = subdirectory(dir.path(), "same");
    let input = same.join("part-aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, same.join("part-"), &NO_OPTIONS);
    let result = call(3, &settings);
    assert_refused(result, OVERWRITE, "input named part-aa");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert_eq!(listing(&same), entries(&["part-aa"]), "entries with the input as part-aa");
    let linked = subdirectory(dir.path(), "linked");
    let data = linked.join("data");
    ::std::fs::write(&data, b"data bytes").unwrap();
    ::std::os::unix::fs::symlink("data", linked.join("part-aa")).unwrap();
    let link_settings = settings_for(&data, linked.join("part-"), &NO_OPTIONS);
    assert_refused(call(3, &link_settings), OVERWRITE, "part-aa links to the input");
    ::std::assert_eq!(::std::fs::read(&data).unwrap(), b"data bytes", "linked input bytes");
    ::std::assert_eq!(::std::fs::read_link(linked.join("part-aa")).unwrap(), Path::new("data"), "link text");
    let hard = subdirectory(dir.path(), "hard");
    let hard_data = hard.join("data");
    ::std::fs::write(&hard_data, b"hard bytes").unwrap();
    ::std::fs::hard_link(&hard_data, hard.join("part-aa")).unwrap();
    let hard_settings = settings_for(&hard_data, hard.join("part-"), &NO_OPTIONS);
    assert_refused(call(3, &hard_settings), OVERWRITE, "part-aa is a hard link of the input");
    ::std::assert_eq!(::std::fs::read(&hard_data).unwrap(), b"hard bytes", "hard-linked input bytes");
    ::std::assert_eq!(listing(&hard), entries(&["data", "part-aa"]), "hard-link entries");
    ''',
    'dash_input_is_compared_with_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let same = subdirectory(dir.path(), "same");
    let other = subdirectory(dir.path(), "other");
    let stdin_path = same.join("part-aa");
    ::std::fs::write(&stdin_path, b"standard input bytes").unwrap();
    let elsewhere = dir.path().join("elsewhere");
    ::std::fs::write(&elsewhere, b"elsewhere bytes").unwrap();
    let same_settings = settings_for("-", same.join("part-"), &NO_OPTIONS);
    let other_settings = settings_for("-", other.join("part-"), &NO_OPTIONS);
    let stdin_reader = File::open(&stdin_path).unwrap();
    let elsewhere_reader = File::open(&elsewhere).unwrap();
    let same_result = {
        let _stdin = StdinGuard::set(stdin_reader.as_raw_fd());
        call(2, &same_settings)
    };
    let other_result = {
        let _stdin = StdinGuard::set(elsewhere_reader.as_raw_fd());
        call(2, &other_settings)
    };
    assert_refused(same_result, OVERWRITE, "part-aa is standard input");
    ::std::assert_eq!(::std::fs::read(&stdin_path).unwrap(), b"standard input bytes", "standard input bytes");
    let writer = created(other_result, "standard input elsewhere");
    assert_fresh(&writer, &other_settings, 2, &other.join("part-aa"), "standard input elsewhere");
    ::std::assert_eq!(::std::fs::read(&elsewhere).unwrap(), b"elsewhere bytes", "elsewhere bytes");
    ''',
    'first_file_open_failures_report_the_quoted_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::write(dir.path().join("plain"), b"plain bytes").unwrap();
    ::std::fs::create_dir(dir.path().join("part-aa")).unwrap();
    let missing = settings_for(dir.path().join("input"), dir.path().join("missing").join("part-"), &NO_OPTIONS);
    let below_file = settings_for(dir.path().join("input"), dir.path().join("plain").join("part-"), &NO_OPTIONS);
    let directory = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let entries_before = listing(dir.path());
    let missing_result = call(2, &missing);
    let below_file_result = call(2, &below_file);
    let directory_result = call(2, &directory);
    assert_refused(missing_result, &quoted_error(&dir.path().join("missing").join("part-aa"), "No such file or directory"),
        "missing parent directory");
    assert_refused(below_file_result, &quoted_error(&dir.path().join("plain").join("part-aa"), "Not a directory"),
        "regular-file parent");
    assert_refused(directory_result, &quoted_error(&dir.path().join("part-aa"), "Is a directory"), "part-aa is a directory");
    ::std::assert_eq!(listing(dir.path()), entries_before, "directory entries");
    ::std::assert_eq!(::std::fs::read(dir.path().join("plain")).unwrap(), b"plain bytes", "plain bytes");
    ''',
    'verbose_announces_the_first_file_before_opening_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = subdirectory(dir.path(), "plain");
    let same = subdirectory(dir.path(), "same");
    let large = subdirectory(dir.path(), "large");
    let input = same.join("part-aa");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let plain_settings = settings_for(plain.join("input"), plain.join("part-"), &["--verbose"]);
    let same_settings = settings_for(&input, same.join("part-"), &["--verbose"]);
    let large_settings = settings_for(large.join("input"), large.join("part-"), &["--verbose", "--numeric-suffixes=100", "-a", "2"]);
    let capture = StdoutCapture::start(dir.path());
    let plain_result = call(2, &plain_settings);
    let plain_printed = capture.finish();
    let capture = StdoutCapture::start(dir.path());
    let same_result = call(2, &same_settings);
    let same_printed = capture.finish();
    let capture = StdoutCapture::start(dir.path());
    let large_result = call(2, &large_settings);
    let large_printed = capture.finish();
    ::std::assert_eq!(String::from_utf8_lossy(&plain_printed), "split-creating-file\n", "standard output for part-aa");
    let writer = created(plain_result, "verbose part-aa");
    assert_fresh(&writer, &plain_settings, 2, &plain.join("part-aa"), "verbose part-aa");
    ::std::assert_eq!(String::from_utf8_lossy(&same_printed), "split-creating-file\n",
        "standard output for part-aa as the input");
    assert_refused(same_result, OVERWRITE, "verbose part-aa as the input");
    ::std::assert_eq!(String::from_utf8_lossy(&large_printed), "", "standard output for a start too large");
    assert_refused(large_result, START_TOO_LARGE, "verbose start too large");
    ::std::assert_eq!(listing(&large), Vec::<OsString>::new(), "entries for a start too large");
    ''',
    'without_verbose_nothing_is_printed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let capture = StdoutCapture::start(dir.path());
    let result = call(7, &settings);
    let printed = capture.finish();
    ::std::assert_eq!(printed, b"", "standard output");
    let writer = created(result, "quiet part-aa");
    assert_fresh(&writer, &settings, 7, &dir.path().join("part-aa"), "quiet part-aa");
    ::std::assert!(!settings.verbose, "verbose flag");
    ''',
    'filter_mode_runs_the_command_for_the_first_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    settings.filter = Some(String::from("tr a-z A-Z > \"$FILE\""));
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let file_variable = ::std::env::var_os("FILE");
    let result = call(3, &settings);
    let file_variable_after = ::std::env::var_os("FILE");
    let mut writer = created(result, "filter writer");
    ::std::assert!(::std::matches!(writer.inner, Writer::Filter(_)), "filter writer variant");
    ::std::assert_eq!(file_variable_after, file_variable, "FILE after the call");
    ::std::assert_eq!((writer.chunk_size, writer.num_lines_remaining_in_current_chunk, writer.num_chunks_written), (3, 3, 0),
        "chunk_size, num_lines_remaining_in_current_chunk, num_chunks_written");
    ::std::assert_eq!(writer.filename_iterator.next(), Some(dir.path().join("part-ab").into_os_string()), "next name");
    writer.inner.write_all(b"filtered first chunk\n").unwrap();
    writer.inner.flush().unwrap();
    ::std::mem::drop(writer);
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-aa")).unwrap(), b"FILTERED FIRST CHUNK\n", "part-aa bytes");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa"]), "directory entries");
    ''',
}
