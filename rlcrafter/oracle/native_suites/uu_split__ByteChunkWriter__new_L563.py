"""Supplemental cases for uu_split::ByteChunkWriter::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 21954
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::Write;
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::{OsStrExt, OsStringExt};
use ::std::os::unix::fs::MetadataExt;
use ::std::path::Path;
use ::uucore::display::Quotable;
use ::uucore::error::{UError, UResult};
use ::uucore::libc;

const START_TOO_LARGE: &str = "split-error-numerical-suffix-start-too-large";
const OVERWRITE: &str = "split-error-would-overwrite-input";
const CREATING: &[u8] = b"split-creating-file\n";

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

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn names(list: &[&str]) -> Vec<OsString> {
    let mut names: Vec<OsString> = list.iter().map(|name| OsString::from(*name)).collect();
    names.sort();
    names
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn created<'a>(result: UResult<ByteChunkWriter<'a>>, label: &str) -> ByteChunkWriter<'a> {
    match result {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

fn refused(result: UResult<ByteChunkWriter<'_>>, label: &str) -> Box<dyn UError> {
    match result {
        Ok(_) => ::std::panic!("{label}: returned a writer"),
        Err(error) => error,
    }
}

fn assert_refusal(error: &dyn UError, text: &str, label: &str) {
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
    ::std::assert_eq!(error.code(), 1, "{label}: error code");
    ::std::assert!(!error.usage(), "{label}: usage requested");
}

/// The state `new` hands back for the first chunk `name`.
fn assert_fresh(writer: &ByteChunkWriter<'_>, settings: &Settings, chunk_size: u64, name: &OsStr, label: &str) {
    ::std::assert!(::std::ptr::eq(writer.settings, settings), "{label}: settings reference");
    ::std::assert_eq!(writer.chunk_size, chunk_size, "{label}: chunk_size");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, chunk_size, "{label}: bytes remaining");
    ::std::assert_eq!(writer.num_chunks_written, 0, "{label}: chunks written");
    ::std::assert_eq!(writer.current_filename.as_os_str(), name, "{label}: current file name");
    ::std::assert!(!writer.error_reported, "{label}: error_reported");
}

/// Device and inode of the file the writer writes to, or None for a filter.
fn inner_identity(writer: &ByteChunkWriter<'_>) -> Option<(u64, u64)> {
    match &writer.inner {
        Writer::File(file) => {
            let metadata = file.metadata().unwrap();
            Some((metadata.dev(), metadata.ino()))
        }
        Writer::Filter(_) => None,
    }
}

fn write_through(writer: &mut ByteChunkWriter<'_>, bytes: &[u8]) {
    writer.inner.write_all(bytes).unwrap();
    writer.inner.flush().unwrap();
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
    'first_chunk_is_created_empty_and_starts_with_full_capacity': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let exit_code = ::uucore::error::get_exit_code();
    let result = ByteChunkWriter::new(7, &settings);
    let mut writer = created(result, "new(7)");
    let first = part(dir.path(), "aa");
    assert_fresh(&writer, &settings, 7, &first, "new(7)");
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa"]), "directory entries");
    ::std::assert_eq!(::std::fs::metadata(&first).unwrap().len(), 0, "first chunk length");
    ::std::assert_eq!(inner_identity(&writer), Some(identity(&first)), "file behind the writer");
    ::std::assert_eq!(writer.filename_iterator.next(), Some(part(dir.path(), "ab")), "next chunk name");
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa"]), "directory entries after the next name");
    write_through(&mut writer, b"abc");
    ::std::assert_eq!(::std::fs::read(&first).unwrap(), b"abc", "bytes written through the writer");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code");
    ''',
    'an_existing_first_chunk_is_truncated_and_reused_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let first = part(dir.path(), "aa");
    let sibling = dir.path().join("sibling");
    ::std::fs::write(&first, b"stale chunk bytes").unwrap();
    ::std::fs::hard_link(&first, &sibling).unwrap();
    let before = identity(&first);
    let result = ByteChunkWriter::new(5, &settings);
    let mut writer = created(result, "existing first chunk");
    assert_fresh(&writer, &settings, 5, &first, "existing first chunk");
    ::std::assert_eq!(identity(&first), before, "first chunk identity");
    ::std::assert_eq!(inner_identity(&writer), Some(before), "file behind the writer");
    ::std::assert_eq!(::std::fs::metadata(&sibling).unwrap().len(), 0, "length seen through a hard link");
    write_through(&mut writer, b"xy");
    ::std::assert_eq!(::std::fs::read(&sibling).unwrap(), b"xy", "bytes seen through a hard link");
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa", "sibling"]), "directory entries");
    ''',
    'chunk_sizes_are_kept_verbatim_as_size_and_capacity': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &[]);
    let first = part(dir.path(), "aa");
    for chunk_size in [0, 1, 2, 1000, 1 << 32, u64::MAX - 1, u64::MAX] {
        ::std::fs::write(&first, b"left over").unwrap();
        let label = ::std::format!("new({chunk_size})");
        let writer = created(ByteChunkWriter::new(chunk_size, &settings), &label);
        assert_fresh(&writer, &settings, chunk_size, &first, &label);
        ::std::assert_eq!(::std::fs::metadata(&first).unwrap().len(), 0, "{label}: first chunk length");
    }
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa"]), "directory entries");
    ''',
    'suffix_options_choose_the_first_name_and_where_names_continue': r'''
    let root = ::tempfile::tempdir().unwrap();
    let variants: [(&[&str], &str, Option<&str>); 9] = [
        (&[], "part-aa", Some("part-ab")),
        (&["-d"], "part-00", Some("part-01")),
        (&["-x"], "part-00", Some("part-01")),
        (&["--numeric-suffixes=42"], "part-42", Some("part-43")),
        (&["--hex-suffixes=fe", "-a", "3"], "part-0fe", Some("part-0ff")),
        (&["-a", "4"], "part-aaaa", Some("part-aaab")),
        (&["--additional-suffix=.txt"], "part-aa.txt", Some("part-ab.txt")),
        (&["-a", "1", "--numeric-suffixes=9"], "part-9", None),
        (&["--numeric-suffixes=99", "-a", "2"], "part-99", None),
    ];
    for (index, (options, first, next)) in variants.iter().enumerate() {
        let dir = root.path().join(::std::format!("variant-{index}"));
        ::std::fs::create_dir(&dir).unwrap();
        let settings = settings_in(&dir, options);
        let label = ::std::format!("{options:?}");
        let mut writer = created(ByteChunkWriter::new(3, &settings), &label);
        assert_fresh(&writer, &settings, 3, dir.join(first).as_os_str(), &label);
        ::std::assert_eq!(listing(&dir), names(&[*first]), "{label}: directory entries");
        ::std::assert_eq!(writer.filename_iterator.next(), next.map(|name| dir.join(name).into_os_string()),
            "{label}: next name");
    }
    ''',
    'non_utf8_prefix_bytes_reach_the_first_chunk_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut settings = settings_in(dir.path(), &[]);
    let mut prefix = dir.path().as_os_str().as_bytes().to_vec();
    prefix.extend_from_slice(b"/p\xff\xfe-");
    settings.prefix = OsString::from_vec(prefix);
    let mut first = settings.prefix.clone().into_vec();
    first.extend_from_slice(b"aa");
    let first = OsString::from_vec(first);
    let mut second = settings.prefix.clone().into_vec();
    second.extend_from_slice(b"ab");
    let second = OsString::from_vec(second);
    let result = ByteChunkWriter::new(2, &settings);
    let mut writer = created(result, "non-UTF-8 prefix");
    assert_fresh(&writer, &settings, 2, &first, "non-UTF-8 prefix");
    ::std::assert_eq!(listing(dir.path()), ::std::vec![OsString::from_vec(b"p\xff\xfe-aa".to_vec())], "directory entries");
    write_through(&mut writer, b"raw bytes");
    ::std::assert_eq!(::std::fs::read(&first).unwrap(), b"raw bytes", "first chunk bytes");
    ::std::assert_eq!(writer.filename_iterator.next(), Some(second), "next chunk name");
    ''',
    'start_values_that_do_not_fit_the_width_are_refused_before_any_file_exists': r'''
    let root = ::tempfile::tempdir().unwrap();
    let variants: [&[&str]; 4] = [
        &["--numeric-suffixes=100", "-a", "2"],
        &["--hex-suffixes=100", "-a", "2"],
        &["--numeric-suffixes=10", "-a", "1"],
        &["--hex-suffixes=10", "-a", "1"],
    ];
    for (index, options) in variants.iter().enumerate() {
        let dir = root.path().join(::std::format!("variant-{index}"));
        ::std::fs::create_dir(&dir).unwrap();
        let settings = settings_in(&dir, options);
        let label = ::std::format!("{options:?}");
        let error = refused(ByteChunkWriter::new(3, &settings), &label);
        assert_refusal(&*error, START_TOO_LARGE, &label);
        ::std::assert_eq!(listing(&dir), Vec::<OsString>::new(), "{label}: directory entries");
    }
    ''',
    'a_first_name_that_is_the_input_is_refused_and_left_untouched': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let first = part(dir.path(), "aa");
    let hard = dir.path().join("input-hard-link").into_os_string();
    let soft = dir.path().join("input-symlink").into_os_string();
    ::std::fs::write(&first, b"input bytes").unwrap();
    ::std::fs::hard_link(&first, &hard).unwrap();
    ::std::os::unix::fs::symlink(&first, &soft).unwrap();
    let before = identity(&first);
    let entries = listing(dir.path());
    for (label, input) in [
        ("input named like the first chunk", &first),
        ("input is a hard link to the first chunk", &hard),
        ("input is a symbolic link to the first chunk", &soft),
    ] {
        let mut settings = settings_in(dir.path(), &[]);
        settings.input = input.clone();
        let error = refused(ByteChunkWriter::new(4, &settings), label);
        assert_refusal(&*error, OVERWRITE, label);
        ::std::assert_eq!(::std::fs::read(&first).unwrap(), b"input bytes", "{label}: input bytes");
        ::std::assert_eq!(identity(&first), before, "{label}: input identity");
        ::std::assert_eq!(listing(dir.path()), entries, "{label}: directory entries");
    }
    ''',
    'open_failures_name_the_quoted_first_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = dir.path().join("plain");
    let taken = dir.path().join("taken");
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::create_dir(&taken).unwrap();
    ::std::fs::create_dir(taken.join("part-aa")).unwrap();
    let entries = listing(dir.path());
    for (label, prefix, strerror) in [
        ("missing directory", dir.path().join("missing").join("part-"), "No such file or directory"),
        ("first name is a directory", taken.join("part-"), "Is a directory"),
        ("prefix below a regular file", plain.join("part-"), "Not a directory"),
    ] {
        let mut settings = settings_in(dir.path(), &[]);
        settings.prefix = prefix.into_os_string();
        let error = refused(ByteChunkWriter::new(4, &settings), label);
        let mut first = settings.prefix.clone();
        first.push("aa");
        assert_refusal(&*error, &::std::format!("{}: {}", first.as_os_str().quote(), strerror), label);
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&taken), names(&["part-aa"]), "entries of the directory holding part-aa");
    ::std::assert_eq!(::std::fs::read(&plain).unwrap(), b"plain bytes", "plain bytes");
    ''',
    'only_verbose_mode_announces_the_first_chunk_on_stdout': r'''
    let root = ::tempfile::tempdir().unwrap();
    let quiet_dir = root.path().join("quiet");
    let verbose_dir = root.path().join("verbose");
    ::std::fs::create_dir(&quiet_dir).unwrap();
    ::std::fs::create_dir(&verbose_dir).unwrap();
    let quiet = settings_in(&quiet_dir, &[]);
    let verbose = settings_in(&verbose_dir, &["--verbose"]);
    let quiet_out = root.path().join("quiet-stdout");
    let verbose_out = root.path().join("verbose-stdout");
    let verbose_result = {
        let _stdout = StdoutRedirect::capture(&verbose_out);
        ByteChunkWriter::new(6, &verbose)
    };
    let quiet_result = {
        let _stdout = StdoutRedirect::capture(&quiet_out);
        ByteChunkWriter::new(6, &quiet)
    };
    let verbose_writer = created(verbose_result, "verbose");
    let quiet_writer = created(quiet_result, "quiet");
    ::std::assert_eq!(::std::fs::read(&verbose_out).unwrap(), CREATING, "verbose stdout bytes");
    ::std::assert_eq!(::std::fs::read(&quiet_out).unwrap(), b"", "quiet stdout bytes");
    assert_fresh(&verbose_writer, &verbose, 6, &part(&verbose_dir, "aa"), "verbose");
    assert_fresh(&quiet_writer, &quiet, 6, &part(&quiet_dir, "aa"), "quiet");
    ::std::assert_eq!(listing(&verbose_dir), names(&["part-aa"]), "verbose directory entries");
    ::std::assert_eq!(listing(&quiet_dir), names(&["part-aa"]), "quiet directory entries");
    ''',
    'the_announcement_comes_before_the_first_chunk_is_checked_or_opened': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let out = dir.path().join("stdout");
    let first = part(dir.path(), "aa");
    ::std::fs::write(&first, b"input bytes").unwrap();
    let mut same = settings_in(dir.path(), &["--verbose"]);
    same.input = first.clone();
    let mut missing = settings_in(dir.path(), &["--verbose"]);
    missing.prefix = dir.path().join("missing").join("part-").into_os_string();
    let (same_result, missing_result) = {
        let _stdout = StdoutRedirect::capture(&out);
        (ByteChunkWriter::new(4, &same), ByteChunkWriter::new(4, &missing))
    };
    let stdout = ::std::fs::read(&out).unwrap();
    assert_refusal(&*refused(same_result, "input aliasing"), OVERWRITE, "input aliasing");
    let missing_first = dir.path().join("missing").join("part-aa").into_os_string();
    assert_refusal(&*refused(missing_result, "missing directory"),
        &::std::format!("{}: No such file or directory", missing_first.as_os_str().quote()), "missing directory");
    ::std::assert_eq!(stdout, [CREATING, CREATING].concat(), "stdout bytes");
    ::std::assert_eq!(::std::fs::read(&first).unwrap(), b"input bytes", "input bytes");
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa", "stdout"]), "directory entries");
    ''',
    'a_failed_announcement_stops_new_before_the_first_chunk_exists': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path(), &["--verbose"]);
    let full = ::std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap();
    let result = {
        let _stdout = StdoutRedirect::to(&full, &dir.path().join("stdout-left-over"));
        ByteChunkWriter::new(4, &settings)
    };
    let error = refused(result, "stdout on /dev/full");
    assert_refusal(&*error, "No space left on device", "stdout on /dev/full");
    ::std::assert_eq!(listing(dir.path()), names(&["stdout-left-over"]), "directory entries");
    ''',
    'localized_announcement_names_the_quoted_first_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let out = dir.path().join("stdout");
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let mut settings = settings_in(dir.path(), &["--verbose", "--additional-suffix=.txt"]);
    settings.prefix = dir.path().join("it's part ").into_os_string();
    let result = {
        let _stdout = StdoutRedirect::capture(&out);
        ByteChunkWriter::new(4, &settings)
    };
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let first = dir.path().join("it's part aa.txt").into_os_string();
    let writer = created(result, "localized verbose");
    let expected = ::std::format!("creating file {}\n", first.as_os_str().quote());
    ::std::assert_eq!(String::from_utf8(::std::fs::read(&out).unwrap()).unwrap(), expected, "stdout text");
    assert_fresh(&writer, &settings, 4, &first, "localized verbose");
    ''',
    'filter_mode_hands_the_first_name_to_the_shell_instead_of_creating_it': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let out = dir.path().join("stdout");
    let mut settings = settings_in(dir.path(), &[]);
    settings.filter = Some(String::from("cat > \"$FILE.out\""));
    let previous = ::std::env::var_os("FILE");
    let exit_code = ::uucore::error::get_exit_code();
    let result = {
        let _shell = EnvGuard::set("SHELL", "/bin/sh");
        let _stdout = StdoutRedirect::capture(&out);
        ByteChunkWriter::new(9, &settings)
    };
    let mut writer = created(result, "filter");
    let first = part(dir.path(), "aa");
    assert_fresh(&writer, &settings, 9, &first, "filter");
    ::std::assert_eq!(inner_identity(&writer), None, "filter writer");
    ::std::assert_eq!(::std::env::var_os("FILE"), previous, "FILE after new");
    write_through(&mut writer, b"filtered bytes");
    ::std::mem::drop(writer);
    let mut shell_output = first.clone();
    shell_output.push(".out");
    ::std::assert_eq!(::std::fs::read(&shell_output).unwrap(), b"filtered bytes", "bytes the shell wrote");
    ::std::assert_eq!(listing(dir.path()), names(&["part-aa.out", "stdout"]), "directory entries");
    ::std::assert_eq!(::std::fs::read(&out).unwrap(), b"", "stdout bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code after the shell finished");
    ''',
}
