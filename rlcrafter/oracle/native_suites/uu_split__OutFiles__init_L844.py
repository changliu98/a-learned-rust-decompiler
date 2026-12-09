"""Supplemental cases for uu_split::OutFiles::init."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 34531
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::Write;
use ::std::os::unix::ffi::{OsStrExt, OsStringExt};
use ::std::os::unix::fs::{MetadataExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

const EXHAUSTED: &str = "split-error-output-file-suffixes-exhausted";
const START_TOO_LARGE: &str = "split-error-numerical-suffix-start-too-large";
const OVERWRITE: &str = "split-error-would-overwrite-input";

/// Settings parsed from `split OPTIONS... INPUT PREFIX`.
fn settings_for(options: &[&str], input: &Path, prefix: impl AsRef<OsStr>) -> Settings {
    let mut args = ::std::vec![OsString::from("split")];
    args.extend(options.iter().map(OsString::from));
    args.push(input.as_os_str().to_os_string());
    args.push(prefix.as_ref().to_os_string());
    let matches = uu_app().try_get_matches_from(args).unwrap();
    Settings::from(&matches, None).unwrap()
}

fn created(result: UResult<OutFiles>, label: &str) -> OutFiles {
    match result {
        Ok(files) => files,
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

/// The exit code and text of the returned error.
fn refused(result: UResult<OutFiles>, label: &str) -> (i32, String) {
    match result {
        Ok(files) => ::std::panic!("{label}: returned {} output files", files.len()),
        Err(error) => (::uucore::error::UError::code(&*error), error.to_string()),
    }
}

fn names(files: &OutFiles) -> Vec<OsString> {
    files.iter().map(|file| file.filename.clone()).collect()
}

/// Whether each output file has a writer, and whether it is new.
fn states(files: &OutFiles) -> Vec<(bool, bool)> {
    files.iter().map(|file| (file.maybe_writer.is_some(), file.is_new)).collect()
}

fn joined(prefix: impl AsRef<OsStr>, suffixes: &[&str]) -> Vec<OsString> {
    suffixes.iter().map(|suffix| {
        let mut name = prefix.as_ref().to_os_string();
        name.push(suffix);
        name
    }).collect()
}

fn file_writer<'a>(file: &'a OutFile, label: &str) -> &'a File {
    match file.maybe_writer.as_ref() {
        Some(Writer::File(handle)) => handle,
        Some(Writer::Filter(_)) => ::std::panic!("{label}: filter writer"),
        None => ::std::panic!("{label}: no writer"),
    }
}

fn is_filter(file: &OutFile) -> bool {
    ::std::matches!(file.maybe_writer, Some(Writer::Filter(_)))
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

fn set_mode(path: &Path, mode: u32) {
    ::std::fs::set_permissions(path, ::std::fs::Permissions::from_mode(mode)).unwrap();
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn with_entries<'a>(mut names: Vec<OsString>, added: impl IntoIterator<Item = &'a str>) -> Vec<OsString> {
    names.extend(added.into_iter().map(OsString::from));
    names.sort();
    names
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

struct UmaskGuard(libc::mode_t);

impl UmaskGuard {
    fn set(mask: libc::mode_t) -> Self {
        Self(unsafe { libc::umask(mask) })
    }
}

impl Drop for UmaskGuard {
    fn drop(&mut self) {
        unsafe { libc::umask(self.0) };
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

struct ProcessSnapshot {
    descriptors: usize,
    umask: String,
    cwd: PathBuf,
    environment: Vec<(OsString, OsString)>,
    exit_code: i32,
}

impl ProcessSnapshot {
    fn take() -> Self {
        let status = ::std::fs::read_to_string("/proc/self/status").unwrap();
        let umask = status.lines().find(|line| line.starts_with("Umask:")).unwrap_or("").to_string();
        let mut environment: Vec<(OsString, OsString)> = ::std::env::vars_os().collect();
        environment.sort();
        Self {
            descriptors: open_fd_count(),
            umask,
            cwd: ::std::env::current_dir().unwrap(),
            environment,
            exit_code: ::uucore::error::get_exit_code(),
        }
    }

    fn assert_unchanged(&self, label: &str) {
        let now = Self::take();
        ::std::assert_eq!(now.descriptors, self.descriptors, "{label}: open descriptors");
        ::std::assert_eq!(now.umask, self.umask, "{label}: umask");
        ::std::assert_eq!(now.cwd, self.cwd, "{label}: current directory");
        ::std::assert!(now.environment == self.environment, "{label}: environment changed");
        ::std::assert_eq!(now.exit_code, self.exit_code, "{label}: uucore exit code");
    }
}
'''
CASES = {
    'optional_writers_name_every_chunk_in_order_and_create_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let before = listing(dir.path());
    let files = created(OutFiles::init(4, &settings, true), "four optional writers");
    ::std::assert_eq!(names(&files), joined(&prefix, &["aa", "ab", "ac", "ad"]), "four optional writers: names");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true); 4], "four optional writers: writers and is_new");
    ::std::assert_eq!(listing(dir.path()), before, "directory entries");
    let one = created(OutFiles::init(1, &settings, true), "one optional writer");
    ::std::assert_eq!(names(&one), joined(&prefix, &["aa"]), "one optional writer: names");
    ::std::assert_eq!(states(&one), ::std::vec![(false, true)], "one optional writer: writers and is_new");
    ::std::assert_eq!(listing(dir.path()), before, "directory entries after one optional writer");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'required_writers_create_each_file_empty_with_its_own_handle': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let before = listing(dir.path());
    let result = {
        let _umask = UmaskGuard::set(0o022);
        OutFiles::init(3, &settings, false)
    };
    let mut files = created(result, "three required writers");
    let paths = joined(&prefix, &["aa", "ab", "ac"]);
    ::std::assert_eq!(names(&files), paths, "names");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true); 3], "writers and is_new");
    ::std::assert!(!files.iter().any(is_filter), "no filter writers");
    for (index, path) in paths.iter().enumerate() {
        let label = ::std::format!("file {index}");
        let metadata = ::std::fs::symlink_metadata(path).unwrap();
        ::std::assert!(metadata.is_file(), "{label}: regular file");
        ::std::assert_eq!(metadata.len(), 0, "{label}: length");
        ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o644, "{label}: mode");
        ::std::assert_eq!(file_identity(file_writer(&files[index], &label)), identity(path), "{label}: handle identity");
    }
    ::std::assert_eq!(listing(dir.path()), with_entries(before, ["part-aa", "part-ab", "part-ac"]), "directory entries");
    for (index, file) in files.iter_mut().enumerate() {
        file.maybe_writer.as_mut().unwrap().write_all(::std::format!("chunk {index}").as_bytes()).unwrap();
    }
    ::std::mem::drop(files);
    for (index, path) in paths.iter().enumerate() {
        ::std::assert_eq!(::std::fs::read(path).unwrap(), ::std::format!("chunk {index}").into_bytes(), "file {index}: bytes");
    }
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'required_writers_truncate_existing_outputs_in_place': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    let stale = dir.path().join("part-ab");
    let sibling = dir.path().join("sibling");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&stale, b"stale bytes").unwrap();
    set_mode(&stale, 0o600);
    ::std::fs::hard_link(&stale, &sibling).unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let before = identity(&stale);
    let files = created(OutFiles::init(3, &settings, false), "three required writers, the second existing");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true); 3], "writers and is_new");
    ::std::assert_eq!(identity(&stale), before, "existing file identity");
    ::std::assert_eq!(file_identity(file_writer(&files[1], "file 1")), before, "file 1: handle identity");
    let metadata = ::std::fs::metadata(&stale).unwrap();
    ::std::assert_eq!(metadata.len(), 0, "existing file length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o600, "existing file mode");
    ::std::assert_eq!(metadata.nlink(), 2, "existing file links");
    ::std::assert_eq!(::std::fs::metadata(&sibling).unwrap().len(), 0, "hard-link sibling length");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'zero_files_give_an_empty_set_and_start_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let before = listing(dir.path());
    let files = created(OutFiles::init(0, &settings, false), "zero required writers");
    ::std::assert_eq!(files.len(), 0, "zero required writers: length");
    let files = created(OutFiles::init(0, &settings, true), "zero optional writers");
    ::std::assert_eq!(files.len(), 0, "zero optional writers: length");
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let mut filtered = settings_for(&[], &input, &prefix);
    filtered.filter = Some("echo ran > \"$FILE.ran\"; cat > /dev/null".to_string());
    let files = created(OutFiles::init(0, &filtered, false), "zero required filter writers");
    ::std::assert_eq!(files.len(), 0, "zero required filter writers: length");
    ::std::assert_eq!(listing(dir.path()), before, "directory entries");
    ''',
    'fixed_width_suffixes_end_with_an_exhaustion_error': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&["-a", "1"], &input, &prefix);
    let before = listing(dir.path());
    let (code, text) = refused(OutFiles::init(27, &settings, true), "27 optional writers, suffix length 1");
    ::std::assert_eq!((code, text.as_str()), (1, EXHAUSTED), "27 optional writers, suffix length 1: error");
    let letters: Vec<String> = (b'a'..=b'z').map(|byte| char::from(byte).to_string()).collect();
    let suffixes: Vec<&str> = letters.iter().map(String::as_str).collect();
    let files = created(OutFiles::init(26, &settings, true), "26 optional writers, suffix length 1");
    ::std::assert_eq!(names(&files), joined(&prefix, &suffixes), "26 optional writers: names");
    ::std::assert_eq!(refused(OutFiles::init(u64::MAX, &settings, true), "u64::MAX optional writers, suffix length 1"),
        (1, EXHAUSTED.to_string()), "u64::MAX optional writers, suffix length 1: error");
    ::std::assert_eq!(listing(dir.path()), before, "directory entries after optional writers");
    let (code, text) = refused(OutFiles::init(27, &settings, false), "27 required writers, suffix length 1");
    ::std::assert_eq!((code, text.as_str()), (1, EXHAUSTED), "27 required writers, suffix length 1: error");
    let created_names: Vec<String> = letters.iter().map(|letter| ::std::format!("part-{letter}")).collect();
    ::std::assert_eq!(listing(dir.path()), with_entries(before, created_names.iter().map(String::as_str)),
        "directory entries after required writers");
    for name in &created_names {
        ::std::assert_eq!(::std::fs::metadata(dir.path().join(name)).unwrap().len(), 0, "{name}: length");
    }
    ''',
    'suffix_options_shape_the_names': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let decimal = settings_for(&["-d"], &input, &prefix);
    let files = created(OutFiles::init(92, &decimal, true), "-d, 92 optional writers");
    let all = names(&files);
    ::std::assert_eq!(all.len(), 92, "-d: count");
    for (index, suffix) in [(0, "00"), (1, "01"), (89, "89"), (90, "9000"), (91, "9001")] {
        ::std::assert_eq!(all[index], joined(&prefix, &[suffix])[0], "-d: name {index}");
    }
    let shapes: [(&[&str], u64, &[(usize, &str)]); 7] = [
        (&[], 652, &[(0, "aa"), (25, "az"), (26, "ba"), (649, "yz"), (650, "zaaa"), (651, "zaab")]),
        (&["-x", "-a", "3", "--additional-suffix=.txt"], 12, &[(0, "000.txt"), (9, "009.txt"), (10, "00a.txt"), (11, "00b.txt")]),
        (&["--numeric-suffixes=5"], 95, &[(0, "05"), (1, "06"), (94, "99")]),
        (&["--numeric-suffixes=8", "-a", "1"], 2, &[(0, "8"), (1, "9")]),
        (&["--hex-suffixes=e", "-a", "1"], 2, &[(0, "e"), (1, "f")]),
        (&["-a", "3"], 2, &[(0, "aaa"), (1, "aab")]),
        (&["--additional-suffix=.part"], 2, &[(0, "aa.part"), (1, "ab.part")]),
    ];
    for (options, count, expected) in shapes {
        let settings = settings_for(options, &input, &prefix);
        let all = names(&created(OutFiles::init(count, &settings, true), &::std::format!("{options:?}")));
        ::std::assert_eq!(all.len() as u64, count, "{options:?}: count");
        for (index, suffix) in expected {
            ::std::assert_eq!(all[*index], joined(&prefix, &[suffix])[0], "{options:?}: name {index}");
        }
    }
    for (options, count) in [(&["--numeric-suffixes=5"][..], 96), (&["--numeric-suffixes=8", "-a", "1"][..], 3),
                             (&["--hex-suffixes=e", "-a", "1"][..], 3)] {
        let settings = settings_for(options, &input, &prefix);
        ::std::assert_eq!(refused(OutFiles::init(count, &settings, true), &::std::format!("{options:?}, {count}")),
            (1, EXHAUSTED.to_string()), "{options:?}, {count} optional writers: error");
    }
    ''',
    'a_suffix_start_too_large_for_its_width_fails_before_any_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&["--numeric-suffixes=100", "-a", "2"], &input, &prefix);
    let before = listing(dir.path());
    let (code, text) = refused(OutFiles::init(0, &settings, false), "start 100, width 2, zero files");
    ::std::assert_eq!((code, text.as_str()), (1, START_TOO_LARGE), "start 100, width 2, zero files: error");
    ::std::assert_eq!(refused(OutFiles::init(3, &settings, true), "start 100, width 2, three optional writers"),
        (1, START_TOO_LARGE.to_string()), "start 100, width 2, three optional writers: error");
    ::std::assert_eq!(refused(OutFiles::init(3, &settings, false), "start 100, width 2, three required writers"),
        (1, START_TOO_LARGE.to_string()), "start 100, width 2, three required writers: error");
    let hexadecimal = settings_for(&["--hex-suffixes=100", "-a", "2"], &input, &prefix);
    ::std::assert_eq!(refused(OutFiles::init(1, &hexadecimal, false), "hex start 0x100, width 2, one required writer"),
        (1, START_TOO_LARGE.to_string()), "hex start 0x100, width 2, one required writer: error");
    let fits = settings_for(&["--numeric-suffixes=99", "-a", "2"], &input, &prefix);
    let files = created(OutFiles::init(1, &fits, true), "start 99, width 2, one optional writer");
    ::std::assert_eq!(names(&files), joined(&prefix, &["99"]), "start 99, width 2: names");
    ::std::assert_eq!(refused(OutFiles::init(2, &fits, true), "start 99, width 2, two optional writers"),
        (1, EXHAUSTED.to_string()), "start 99, width 2, two optional writers: error");
    ::std::assert_eq!(listing(dir.path()), before, "directory entries");
    ''',
    'writers_that_cannot_be_opened_stay_empty_without_a_filter': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let prefix = dir.path().join("part-");
    let input = dir.path().join("part-ac");
    let directory = dir.path().join("part-ab");
    ::std::fs::create_dir(&directory).unwrap();
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let files = created(OutFiles::init(4, &settings, false), "four required writers, the second a directory, the third the input");
    ::std::assert_eq!(names(&files), joined(&prefix, &["aa", "ab", "ac", "ad"]), "names");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true), (false, true), (false, true), (true, true)], "writers and is_new");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert!(::std::fs::metadata(&directory).unwrap().is_dir(), "directory kept");
    ::std::assert_eq!(listing(&directory), Vec::<OsString>::new(), "directory entries");
    ::std::assert_eq!(::std::fs::metadata(dir.path().join("part-aa")).unwrap().len(), 0, "part-aa length");
    ::std::assert_eq!(::std::fs::metadata(dir.path().join("part-ad")).unwrap().len(), 0, "part-ad length");
    let missing = settings_for(&[], &input, dir.path().join("missing").join("part-"));
    let files = created(OutFiles::init(2, &missing, false), "prefix in a missing directory");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true); 2], "prefix in a missing directory: writers and is_new");
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("missing")).is_err(), "missing directory not created");
    ''',
    'a_filter_failure_ends_initialisation_with_its_error': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let prefix = dir.path().join("part-");
    let input = dir.path().join("part-ab");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let mut settings = settings_for(&[], &input, &prefix);
    settings.filter = Some("cat > \"$FILE\"".to_string());
    let exit_code = ::uucore::error::get_exit_code();
    let (code, text) = refused(OutFiles::init(3, &settings, false), "filter, the second name is the input");
    ::std::assert_eq!((code, text.as_str()), (1, OVERWRITE), "filter, the second name is the input: error");
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-aa")).unwrap(), b"", "part-aa written by the first command");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("part-ac")).is_err(), "part-ac not created");
    ::std::assert_eq!(::std::env::var_os("FILE"), Some(OsString::from("previous FILE value")), "FILE after the call");
    ::std::assert_eq!(::uucore::error::get_exit_code(), exit_code, "uucore exit code");
    let files = created(OutFiles::init(3, &settings, true), "filter, three optional writers");
    ::std::assert_eq!(states(&files), ::std::vec![(false, true); 3], "filter, optional writers: writers and is_new");
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("part-ac")).is_err(), "part-ac not created by optional writers");
    let mut unstartable = settings_for(&[], &dir.path().join("other-input"), dir.path().join("shell-"));
    unstartable.filter = Some("cat > \"$FILE\"".to_string());
    let result = {
        let _missing_shell = EnvGuard::set("SHELL", "/nonexistent/rlcrafter-shell");
        OutFiles::init(2, &unstartable, false)
    };
    ::std::assert_eq!(refused(result, "filter, shell that cannot start"), (1, "No such file or directory".to_string()),
        "filter, shell that cannot start: error");
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("shell-aa")).is_err(), "shell-aa not created");
    ''',
    'filter_writers_feed_each_chunk_to_its_own_command': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let mut settings = settings_for(&[], &input, &prefix);
    settings.filter = Some("cat > \"$FILE\"".to_string());
    let result = OutFiles::init(2, &settings, false);
    let file_variable = ::std::env::var_os("FILE");
    let mut files = created(result, "two filter writers");
    ::std::assert_eq!(file_variable, Some(OsString::from("previous FILE value")), "FILE after the call");
    ::std::assert_eq!(names(&files), joined(&prefix, &["aa", "ab"]), "names");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true); 2], "writers and is_new");
    ::std::assert!(files.iter().all(is_filter), "filter writers");
    files[0].maybe_writer.as_mut().unwrap().write_all(b"first chunk").unwrap();
    files[1].maybe_writer.as_mut().unwrap().write_all(b"second chunk").unwrap();
    ::std::mem::drop(files);
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-aa")).unwrap(), b"first chunk", "part-aa bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join("part-ab")).unwrap(), b"second chunk", "part-ab bytes");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'non_utf8_prefix_and_additional_suffix_bytes_are_kept': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let prefix = dir.path().join(OsStr::from_bytes(b"p\xff-")).into_os_string();
    let args = [OsString::from("split"), OsString::from("--additional-suffix"), OsString::from_vec(::std::vec![0xfe]),
                input.clone().into_os_string(), prefix.clone()];
    let settings = Settings::from(&uu_app().try_get_matches_from(args).unwrap(), None).unwrap();
    let files = created(OutFiles::init(2, &settings, false), "non-UTF-8 prefix and additional suffix");
    let expected: Vec<OsString> = [&b"aa\xfe"[..], &b"ab\xfe"[..]].iter().map(|suffix| {
        let mut name = prefix.clone();
        name.push(OsStr::from_bytes(suffix));
        name
    }).collect();
    ::std::assert_eq!(names(&files), expected, "names");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true); 2], "writers and is_new");
    let mut entries: Vec<Vec<u8>> = listing(dir.path()).into_iter().map(OsStringExt::into_vec).collect();
    entries.sort();
    ::std::assert_eq!(entries, ::std::vec![b"input".to_vec(), b"p\xff-aa\xfe".to_vec(), b"p\xff-ab\xfe".to_vec()], "directory entries");
    for (index, name) in expected.iter().enumerate() {
        ::std::assert_eq!(file_identity(file_writer(&files[index], "non-UTF-8 name")), identity(name), "file {index}: handle identity");
    }
    ''',
    'initialisation_leaves_descriptors_umask_cwd_environment_and_exit_code_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o027);
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let input = dir.path().join("input");
    let prefix = dir.path().join("part-");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&[], &input, &prefix);
    let narrow = settings_for(&["-a", "1"], &input, &prefix);
    let mut filtered = settings_for(&[], &input, dir.path().join("filtered-"));
    filtered.filter = Some("cat > \"$FILE\"".to_string());
    let before = ProcessSnapshot::take();
    let files = created(OutFiles::init(3, &settings, false), "three required writers");
    ::std::assert_eq!(states(&files), ::std::vec![(true, true); 3], "three required writers: writers and is_new");
    ::std::mem::drop(files);
    before.assert_unchanged("three required writers");
    let files = created(OutFiles::init(3, &settings, true), "three optional writers");
    ::std::mem::drop(files);
    before.assert_unchanged("three optional writers");
    let (code, text) = refused(OutFiles::init(27, &narrow, false), "27 required writers, suffix length 1");
    ::std::assert_eq!((code, text.as_str()), (1, EXHAUSTED), "27 required writers, suffix length 1: error");
    before.assert_unchanged("27 required writers, suffix length 1");
    let files = created(OutFiles::init(2, &filtered, false), "two filter writers");
    ::std::mem::drop(files);
    before.assert_unchanged("two filter writers");
    ''',
}
