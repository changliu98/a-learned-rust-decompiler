"""Supplemental cases for uu_split::LineChunkWriter::start_new_chunk."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 29925
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::MetadataExt;
use ::std::path::Path;
use ::uucore::display::Quotable;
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

fn names_for(settings: &Settings) -> FilenameIterator<'_> {
    match FilenameIterator::new(&settings.prefix, &settings.suffix) {
        Ok(names) => names,
        Err(error) => ::std::panic!("FilenameIterator::new: {error}"),
    }
}

fn call(settings: &Settings, names: &mut FilenameIterator<'_>) -> ::std::io::Result<Writer> {
    LineChunkWriter::start_new_chunk(settings, names)
}

fn opened(result: ::std::io::Result<Writer>, label: &str) -> Writer {
    match result {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

fn assert_other_error(result: ::std::io::Result<Writer>, text: &str, label: &str) {
    let error = match result {
        Ok(_) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

fn file_of<'w>(writer: &'w Writer, label: &str) -> &'w File {
    match writer {
        Writer::File(file) => file,
        Writer::Filter(_) => ::std::panic!("{label}: a filter writer"),
    }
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

fn quoted_error(path: &Path, reason: &str) -> String {
    ::std::format!("{}: {}", path.as_os_str().quote(), reason)
}

fn write_through(mut writer: Writer, bytes: &[u8]) {
    writer.write_all(bytes).unwrap();
    writer.flush().unwrap();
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
    'each_call_creates_the_next_name_and_returns_its_writer': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut names = names_for(&settings);
    let first = call(&settings, &mut names);
    let first = opened(first, "first call");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa"]), "entries after the first call");
    let second = opened(call(&settings, &mut names), "second call");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab"]), "entries after the second call");
    let third = opened(call(&settings, &mut names), "third call");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab", "part-ac"]), "entries after the third call");
    for (writer, name) in [(&first, "part-aa"), (&second, "part-ab"), (&third, "part-ac")] {
        let path = dir.path().join(name);
        ::std::assert_eq!(file_identity(file_of(writer, name)), identity(&path), "{name}: handle identity");
        ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 0, "{name}: length");
    }
    write_through(first, b"first chunk\n");
    write_through(second, b"second\n");
    write_through(third, b"3");
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-aa")).unwrap(), b"first chunk\n", "part-aa bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-ab")).unwrap(), b"second\n", "part-ab bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-ac")).unwrap(), b"3", "part-ac bytes");
    ::std::assert_eq!(names.next(), Some(dir.path().join("part-ad").into_os_string()), "next name after three calls");
    ''',
    'existing_chunk_files_are_truncated_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let first_path = dir.path().join("part-aa");
    let second_path = dir.path().join("part-ab");
    ::std::fs::write(&first_path, b"stale first chunk").unwrap();
    ::std::fs::write(&second_path, b"stale second chunk").unwrap();
    let before = identity(&first_path);
    let settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut names = names_for(&settings);
    let writer = call(&settings, &mut names);
    let mut writer = opened(writer, "existing part-aa");
    ::std::assert_eq!(identity(&first_path), before, "part-aa identity");
    ::std::assert_eq!(file_identity(file_of(&writer, "part-aa")), before, "handle identity");
    ::std::assert_eq!(::std::fs::metadata(&first_path).unwrap().len(), 0, "part-aa length");
    ::std::assert_eq!(::std::fs::read(&second_path).unwrap(), b"stale second chunk", "part-ab bytes");
    writer.write_all(b"new").unwrap();
    ::std::assert_eq!(::std::fs::read(&first_path).unwrap(), b"new", "part-aa bytes after a write");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab"]), "directory entries");
    ''',
    'fixed_width_names_run_out_with_the_exhausted_error': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let decimal = settings_for(dir.path().join("input"), dir.path().join("dec-"), &["--numeric-suffixes=8", "-a", "1"]);
    let mut decimal_names = names_for(&decimal);
    let results: Vec<::std::io::Result<Writer>> = (0..4).map(|_| call(&decimal, &mut decimal_names)).collect();
    let mut results = results.into_iter();
    let eight = opened(results.next().unwrap(), "dec-8");
    let nine = opened(results.next().unwrap(), "dec-9");
    assert_other_error(results.next().unwrap(), EXHAUSTED, "decimal call after dec-9");
    assert_other_error(results.next().unwrap(), EXHAUSTED, "second decimal call after dec-9");
    ::std::assert_eq!(file_identity(file_of(&eight, "dec-8")), identity(dir.path().join("dec-8")), "dec-8 handle identity");
    ::std::assert_eq!(file_identity(file_of(&nine, "dec-9")), identity(dir.path().join("dec-9")), "dec-9 handle identity");
    ::std::assert_eq!(decimal_names.next(), None, "decimal names after exhaustion");
    let hex = settings_for(dir.path().join("input"), dir.path().join("hex-"), &["--hex-suffixes=e", "-a", "1"]);
    let mut hex_names = names_for(&hex);
    let hex_results: Vec<::std::io::Result<Writer>> = (0..3).map(|_| call(&hex, &mut hex_names)).collect();
    let mut hex_results = hex_results.into_iter();
    let fourteen = opened(hex_results.next().unwrap(), "hex-e");
    let fifteen = opened(hex_results.next().unwrap(), "hex-f");
    assert_other_error(hex_results.next().unwrap(), EXHAUSTED, "hexadecimal call after hex-f");
    ::std::assert_eq!(file_identity(file_of(&fourteen, "hex-e")), identity(dir.path().join("hex-e")), "hex-e handle identity");
    ::std::assert_eq!(file_identity(file_of(&fifteen, "hex-f")), identity(dir.path().join("hex-f")), "hex-f handle identity");
    let alphabetic = settings_for(dir.path().join("input"), dir.path().join("abc-"), &["-a", "1"]);
    let mut alphabetic_names = names_for(&alphabetic);
    let mut writers = Vec::new();
    for letter in b'a'..=b'z' {
        let label = ::std::format!("abc-{}", letter as char);
        writers.push(opened(call(&alphabetic, &mut alphabetic_names), &label));
    }
    assert_other_error(call(&alphabetic, &mut alphabetic_names), EXHAUSTED, "alphabetic call after abc-z");
    let mut expected = ::std::vec![String::from("dec-8"), String::from("dec-9"), String::from("hex-e"), String::from("hex-f")];
    expected.extend((b'a'..=b'z').map(|letter| ::std::format!("abc-{}", letter as char)));
    ::std::assert_eq!(listing(dir.path()), entries(&expected), "directory entries");
    ::std::assert_eq!(writers.len(), 26, "alphabetic writers");
    ''',
    'a_name_that_is_the_input_is_refused_and_consumed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("part-ab");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, dir.path().join("part-"), &NO_OPTIONS);
    let mut names = names_for(&settings);
    let first = call(&settings, &mut names);
    let second = call(&settings, &mut names);
    let third = call(&settings, &mut names);
    let first = opened(first, "part-aa");
    assert_other_error(second, OVERWRITE, "part-ab is the input");
    let third = opened(third, "part-ac");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab", "part-ac"]), "directory entries");
    ::std::assert_eq!(file_identity(file_of(&first, "part-aa")), identity(dir.path().join("part-aa")), "part-aa handle identity");
    ::std::assert_eq!(file_identity(file_of(&third, "part-ac")), identity(dir.path().join("part-ac")), "part-ac handle identity");
    ::std::assert_eq!(names.next(), Some(dir.path().join("part-ad").into_os_string()), "next name");
    ''',
    'names_aliasing_the_input_through_links_are_refused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let data = dir.path().join("data");
    ::std::fs::write(&data, b"data bytes").unwrap();
    ::std::os::unix::fs::symlink(&data, dir.path().join("part-aa")).unwrap();
    ::std::fs::hard_link(&data, dir.path().join("part-ab")).unwrap();
    ::std::os::unix::fs::symlink("data", dir.path().join("part-ac")).unwrap();
    let settings = settings_for(&data, dir.path().join("part-"), &NO_OPTIONS);
    let mut names = names_for(&settings);
    let results: Vec<::std::io::Result<Writer>> = (0..4).map(|_| call(&settings, &mut names)).collect();
    let mut results = results.into_iter();
    assert_other_error(results.next().unwrap(), OVERWRITE, "part-aa is an absolute link to the input");
    assert_other_error(results.next().unwrap(), OVERWRITE, "part-ab is a hard link of the input");
    assert_other_error(results.next().unwrap(), OVERWRITE, "part-ac is a relative link to the input");
    let fourth = opened(results.next().unwrap(), "part-ad");
    ::std::assert_eq!(file_identity(file_of(&fourth, "part-ad")), identity(dir.path().join("part-ad")), "part-ad handle identity");
    ::std::assert_eq!(::std::fs::read(&data).unwrap(), b"data bytes", "input bytes");
    ::std::assert_eq!(::std::fs::read_link(dir.path().join("part-aa")).unwrap(), data, "part-aa link text");
    ::std::assert_eq!(::std::fs::read_link(dir.path().join("part-ac")).unwrap(), Path::new("data"), "part-ac link text");
    ::std::assert_eq!(listing(dir.path()), entries(&["data", "part-aa", "part-ab", "part-ac", "part-ad"]), "directory entries");
    ''',
    'dash_input_is_compared_with_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let stdin_path = dir.path().join("part-ab");
    ::std::fs::write(&stdin_path, b"standard input bytes").unwrap();
    let settings = settings_for("-", dir.path().join("part-"), &NO_OPTIONS);
    let mut names = names_for(&settings);
    let reader = File::open(&stdin_path).unwrap();
    let results: Vec<::std::io::Result<Writer>> = {
        let _stdin = StdinGuard::set(reader.as_raw_fd());
        (0..3).map(|_| call(&settings, &mut names)).collect()
    };
    let mut results = results.into_iter();
    let first = opened(results.next().unwrap(), "part-aa with standard input on part-ab");
    assert_other_error(results.next().unwrap(), OVERWRITE, "part-ab is standard input");
    let third = opened(results.next().unwrap(), "part-ac with standard input on part-ab");
    ::std::assert_eq!(::std::fs::read(&stdin_path).unwrap(), b"standard input bytes", "standard input bytes");
    ::std::assert_eq!(file_identity(file_of(&first, "part-aa")), identity(dir.path().join("part-aa")), "part-aa handle identity");
    ::std::assert_eq!(file_identity(file_of(&third, "part-ac")), identity(dir.path().join("part-ac")), "part-ac handle identity");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa", "part-ab", "part-ac"]), "directory entries");
    ''',
    'open_failures_report_the_quoted_name_and_consume_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::write(dir.path().join("plain"), b"plain bytes").unwrap();
    ::std::fs::create_dir(dir.path().join("part-aa")).unwrap();
    let missing = settings_for(dir.path().join("input"), dir.path().join("missing").join("part-"), &NO_OPTIONS);
    let below_file = settings_for(dir.path().join("input"), dir.path().join("plain").join("part-"), &NO_OPTIONS);
    let directory = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    let mut missing_names = names_for(&missing);
    let mut below_file_names = names_for(&below_file);
    let mut directory_names = names_for(&directory);
    let entries_before = listing(dir.path());
    let missing_result = call(&missing, &mut missing_names);
    let below_file_result = call(&below_file, &mut below_file_names);
    let directory_result = call(&directory, &mut directory_names);
    assert_other_error(missing_result, &quoted_error(&dir.path().join("missing").join("part-aa"), "No such file or directory"),
        "missing parent directory");
    assert_other_error(below_file_result, &quoted_error(&dir.path().join("plain").join("part-aa"), "Not a directory"),
        "regular-file parent");
    assert_other_error(directory_result, &quoted_error(&dir.path().join("part-aa"), "Is a directory"),
        "part-aa is a directory");
    ::std::assert_eq!(listing(dir.path()), entries_before, "directory entries after the failures");
    ::std::assert_eq!(::std::fs::read(dir.path().join("plain")).unwrap(), b"plain bytes", "plain bytes");
    ::std::assert_eq!(missing_names.next(), Some(dir.path().join("missing").join("part-ab").into_os_string()),
        "next name after the missing parent");
    ::std::assert_eq!(below_file_names.next(), Some(dir.path().join("plain").join("part-ab").into_os_string()),
        "next name after the regular-file parent");
    let next = opened(call(&directory, &mut directory_names), "part-ab after the directory");
    ::std::assert_eq!(file_identity(file_of(&next, "part-ab")), identity(dir.path().join("part-ab")), "part-ab handle identity");
    ::std::assert!(::std::fs::metadata(dir.path().join("part-aa")).unwrap().is_dir(), "part-aa still a directory");
    ''',
    'non_utf8_prefix_and_additional_suffix_bytes_are_kept': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let prefix = dir.path().join(OsStr::from_bytes(b"p\xff-"));
    let options = [OsStr::new("--additional-suffix"), OsStr::from_bytes(b".\xfe")];
    let settings = settings_for(dir.path().join("input"), &prefix, &options);
    let mut names = names_for(&settings);
    let first = call(&settings, &mut names);
    let second = call(&settings, &mut names);
    let first = opened(first, "first non-UTF-8 name");
    let second = opened(second, "second non-UTF-8 name");
    let first_name = OsStr::from_bytes(b"p\xff-aa.\xfe");
    let second_name = OsStr::from_bytes(b"p\xff-ab.\xfe");
    ::std::assert_eq!(listing(dir.path()), entries(&[first_name, second_name]), "directory entries");
    ::std::assert_eq!(file_identity(file_of(&first, "first")), identity(dir.path().join(first_name)), "first handle identity");
    ::std::assert_eq!(file_identity(file_of(&second, "second")), identity(dir.path().join(second_name)), "second handle identity");
    write_through(first, b"one");
    write_through(second, b"two");
    ::std::assert_eq!(::std::fs::read(dir.path().join(first_name)).unwrap(), b"one", "first bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join(second_name)).unwrap(), b"two", "second bytes");
    ''',
    'decimal_and_hexadecimal_suffixes_name_the_chunks': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let decimal = settings_for(dir.path().join("input"), dir.path().join("d-"), &["-d", "--additional-suffix=.txt"]);
    let hex = settings_for(dir.path().join("input"), dir.path().join("x-"), &["--hex-suffixes=9", "-a", "2"]);
    let mut decimal_names = names_for(&decimal);
    let mut hex_names = names_for(&hex);
    let decimal_writers = [call(&decimal, &mut decimal_names), call(&decimal, &mut decimal_names)];
    let hex_writers = [call(&hex, &mut hex_names), call(&hex, &mut hex_names)];
    let mut held = Vec::new();
    for (result, name) in decimal_writers.into_iter().zip(["d-00.txt", "d-01.txt"]) {
        let writer = opened(result, name);
        ::std::assert_eq!(file_identity(file_of(&writer, name)), identity(dir.path().join(name)), "{name}: handle identity");
        held.push(writer);
    }
    for (result, name) in hex_writers.into_iter().zip(["x-09", "x-0a"]) {
        let writer = opened(result, name);
        ::std::assert_eq!(file_identity(file_of(&writer, name)), identity(dir.path().join(name)), "{name}: handle identity");
        held.push(writer);
    }
    ::std::assert_eq!(listing(dir.path()), entries(&["d-00.txt", "d-01.txt", "x-09", "x-0a"]), "directory entries");
    ::std::assert_eq!(decimal_names.next(), Some(dir.path().join("d-02.txt").into_os_string()), "next decimal name");
    ::std::assert_eq!(hex_names.next(), Some(dir.path().join("x-0b").into_os_string()), "next hexadecimal name");
    ::std::assert_eq!(held.len(), 4, "writers");
    ''',
    'verbose_announces_each_name_before_opening_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("part-8");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, dir.path().join("part-"), &["--verbose", "--numeric-suffixes=7", "-a", "1"]);
    let mut names = names_for(&settings);
    let capture = StdoutCapture::start(dir.path());
    let results: Vec<::std::io::Result<Writer>> = (0..4).map(|_| call(&settings, &mut names)).collect();
    let printed = capture.finish();
    ::std::assert!(settings.verbose, "--verbose parsed");
    ::std::assert_eq!(String::from_utf8_lossy(&printed), "split-creating-file\n".repeat(3),
        "standard output for part-7, part-8 and part-9");
    let mut results = results.into_iter();
    let seven = opened(results.next().unwrap(), "part-7");
    assert_other_error(results.next().unwrap(), OVERWRITE, "part-8 is the input");
    let nine = opened(results.next().unwrap(), "part-9");
    assert_other_error(results.next().unwrap(), EXHAUSTED, "call after part-9");
    ::std::assert_eq!(file_identity(file_of(&seven, "part-7")), identity(dir.path().join("part-7")), "part-7 handle identity");
    ::std::assert_eq!(file_identity(file_of(&nine, "part-9")), identity(dir.path().join("part-9")), "part-9 handle identity");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-7", "part-8", "part-9"]), "directory entries");
    ''',
    'filter_writer_pipes_bytes_to_the_command_with_file_set': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_for(dir.path().join("input"), dir.path().join("part-"), &NO_OPTIONS);
    settings.filter = Some(String::from("tr a-z A-Z > \"$FILE\""));
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let file_variable = ::std::env::var_os("FILE");
    let mut names = names_for(&settings);
    let result = call(&settings, &mut names);
    let file_variable_after = ::std::env::var_os("FILE");
    let mut writer = opened(result, "filter writer");
    ::std::assert!(::std::matches!(writer, Writer::Filter(_)), "filter writer variant");
    ::std::assert_eq!(file_variable_after, file_variable, "FILE after the call");
    writer.write_all(b"filtered chunk\n").unwrap();
    writer.flush().unwrap();
    ::std::mem::drop(writer);
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-aa")).unwrap(), b"FILTERED CHUNK\n", "part-aa bytes");
    ::std::assert_eq!(listing(dir.path()), entries(&["part-aa"]), "directory entries");
    ::std::assert_eq!(names.next(), Some(dir.path().join("part-ab").into_os_string()), "next name");
    ''',
}
