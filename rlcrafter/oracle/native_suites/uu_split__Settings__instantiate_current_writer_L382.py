"""Supplemental cases for uu_split::Settings::instantiate_current_writer."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 14631
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{ErrorKind, Seek, SeekFrom, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::fs::{MetadataExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::uucore::display::Quotable;
use ::uucore::libc;

const OVERWRITE: &str = "split-error-would-overwrite-input";
const REOPEN: &str = "split-error-unable-to-reopen-file";
const KERNEL_O_LARGEFILE: i32 = 0o100000;

/// Settings parsed from `split INPUT unused-prefix-`, with `filter` as their filter command.
fn settings_for(input: impl AsRef<OsStr>, filter: Option<&str>) -> Settings {
    let args = [OsString::from("split"), input.as_ref().to_os_string(), OsString::from("unused-prefix-")];
    let matches = uu_app().try_get_matches_from(args).unwrap();
    let mut settings = Settings::from(&matches, None).unwrap();
    settings.filter = filter.map(String::from);
    settings
}

fn call(settings: &Settings, output: impl AsRef<OsStr>, is_new: bool) -> ::std::io::Result<Writer> {
    settings.instantiate_current_writer(output.as_ref(), is_new)
}

fn opened(result: ::std::io::Result<Writer>, label: &str) -> File {
    match result {
        Ok(Writer::File(file)) => file,
        Ok(Writer::Filter(_)) => ::std::panic!("{label}: returned a filter writer"),
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

fn filtered(result: ::std::io::Result<Writer>, label: &str) -> Writer {
    match result {
        Ok(writer @ Writer::Filter(_)) => writer,
        Ok(Writer::File(_)) => ::std::panic!("{label}: returned a file writer"),
        Err(error) => ::std::panic!("{label}: {error}"),
    }
}

/// The text of the returned error, which must be `ErrorKind::Other` without an OS error code.
fn failed(result: ::std::io::Result<Writer>, label: &str) -> String {
    let error = match result {
        Ok(_) => ::std::panic!("{label}: returned a writer"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    error.to_string()
}

fn quoted_error(name: impl AsRef<OsStr>, strerror: &str) -> String {
    ::std::format!("{}: {}", name.as_ref().quote(), strerror)
}

fn status_flags(file: &File) -> i32 {
    let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
    ::std::assert!(flags >= 0, "fcntl F_GETFL");
    flags & !KERNEL_O_LARGEFILE
}

fn descriptor_flags(file: &File) -> i32 {
    let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) };
    ::std::assert!(flags >= 0, "fcntl F_GETFD");
    flags
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn file_identity(file: &File) -> (u64, u64) {
    let metadata = file.metadata().unwrap();
    (metadata.dev(), metadata.ino())
}

fn mode_of(path: impl AsRef<Path>) -> u32 {
    ::std::fs::metadata(path).unwrap().permissions().mode() & 0o7777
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

fn with_entry(mut names: Vec<OsString>, name: impl AsRef<OsStr>) -> Vec<OsString> {
    names.push(name.as_ref().to_os_string());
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

struct ModeGuard {
    path: PathBuf,
    mode: u32,
}

impl ModeGuard {
    fn set(path: &Path, mode: u32) -> Self {
        let previous = ::std::fs::symlink_metadata(path).unwrap().permissions().mode() & 0o7777;
        set_mode(path, mode);
        Self { path: path.to_path_buf(), mode: previous }
    }
}

impl Drop for ModeGuard {
    fn drop(&mut self) {
        let _ = ::std::fs::set_permissions(&self.path, ::std::fs::Permissions::from_mode(self.mode));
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

/// Puts `fd` on descriptor 0 until dropped.
struct StdinGuard(i32);

impl StdinGuard {
    fn set(fd: i32) -> Self {
        let saved = unsafe { libc::dup(0) };
        ::std::assert!(saved >= 0, "dup(0)");
        ::std::assert!(unsafe { libc::dup2(fd, 0) } == 0, "dup2 onto descriptor 0");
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

struct CwdGuard(PathBuf);

impl CwdGuard {
    fn enter(dir: &Path) -> Self {
        let previous = ::std::env::current_dir().unwrap();
        ::std::env::set_current_dir(dir).unwrap();
        Self(previous)
    }
}

impl Drop for CwdGuard {
    fn drop(&mut self) {
        let _ = ::std::env::set_current_dir(&self.0);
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
    'new_output_is_created_empty_write_only_with_the_umask_mode': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let settings = settings_for(&input, None);
    let output = dir.path().join("output");
    let before = listing(dir.path());
    let result = {
        let _umask = UmaskGuard::set(0o027);
        call(&settings, &output, true)
    };
    let mut file = opened(result, "new output, umask 027");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert!(metadata.is_file(), "new output: regular file");
    ::std::assert_eq!(metadata.len(), 0, "new output: length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "new output: mode");
    ::std::assert_eq!(file_identity(&file), identity(&output), "new output: handle identity");
    ::std::assert_eq!(status_flags(&file), libc::O_WRONLY, "new output: F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(descriptor_flags(&file), libc::FD_CLOEXEC, "new output: F_GETFD");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "new output: offset");
    ::std::assert_eq!(listing(dir.path()), with_entry(before, "output"), "directory entries");
    file.write_all(b"abcdef").unwrap();
    file.seek(SeekFrom::Start(2)).unwrap();
    file.write_all(b"Z").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"abZdef", "new output: bytes after write, seek to 2 and write");
    for mask in [0o000, 0o022, 0o077] {
        let path = dir.path().join(::std::format!("output-{mask:03o}"));
        let result = {
            let _umask = UmaskGuard::set(mask);
            call(&settings, &path, true)
        };
        let label = ::std::format!("new output, umask {mask:03o}");
        let file = opened(result, &label);
        ::std::assert_eq!(mode_of(&path), 0o666 & !mask, "{label}: mode");
        ::std::assert_eq!(file_identity(&file), identity(&path), "{label}: handle identity");
        ::std::assert_eq!(file.metadata().unwrap().len(), 0, "{label}: length");
    }
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'existing_output_is_truncated_in_place_when_new': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let output = dir.path().join("output");
    let sibling = dir.path().join("sibling");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&output, b"stale output bytes").unwrap();
    set_mode(&output, 0o640);
    ::std::fs::hard_link(&output, &sibling).unwrap();
    let settings = settings_for(&input, None);
    let before = identity(&output);
    let entries = listing(dir.path());
    let mut file = opened(call(&settings, &output, true), "existing output, new");
    let metadata = ::std::fs::symlink_metadata(&output).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "output identity");
    ::std::assert_eq!(file_identity(&file), before, "handle identity");
    ::std::assert_eq!(metadata.len(), 0, "output length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o640, "output mode");
    ::std::assert_eq!(metadata.nlink(), 2, "output links");
    ::std::assert_eq!(status_flags(&file), libc::O_WRONLY, "F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(descriptor_flags(&file), libc::FD_CLOEXEC, "F_GETFD");
    ::std::assert_eq!(file.stream_position().unwrap(), 0, "offset");
    file.write_all(b"abcdef").unwrap();
    file.seek(SeekFrom::Start(2)).unwrap();
    file.write_all(b"Z").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&sibling).unwrap(), b"abZdef", "bytes seen through the hard-link sibling");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'existing_output_is_reopened_for_appending_when_not_new': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let output = dir.path().join("output");
    let link = dir.path().join("output-link");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&output, b"old ").unwrap();
    set_mode(&output, 0o600);
    ::std::os::unix::fs::symlink("output", &link).unwrap();
    let settings = settings_for(&input, None);
    let before = identity(&output);
    let entries = listing(dir.path());
    let mut file = opened(call(&settings, &output, false), "existing output, not new");
    let metadata = ::std::fs::metadata(&output).unwrap();
    ::std::assert_eq!((metadata.dev(), metadata.ino()), before, "output identity");
    ::std::assert_eq!(file_identity(&file), before, "handle identity");
    ::std::assert_eq!(metadata.len(), 4, "output length");
    ::std::assert_eq!(metadata.permissions().mode() & 0o7777, 0o600, "output mode");
    ::std::assert_eq!(status_flags(&file), libc::O_WRONLY | libc::O_APPEND, "F_GETFL without O_LARGEFILE");
    ::std::assert_eq!(descriptor_flags(&file), libc::FD_CLOEXEC, "F_GETFD");
    file.write_all(b"new").unwrap();
    file.seek(SeekFrom::Start(0)).unwrap();
    file.write_all(b"!").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"old new!", "bytes after write, seek to 0 and write");
    let mut file = opened(call(&settings, &link, false), "symbolic link to the output, not new");
    ::std::assert_eq!(file_identity(&file), before, "link: handle identity");
    ::std::assert_eq!(status_flags(&file), libc::O_WRONLY | libc::O_APPEND, "link: F_GETFL without O_LARGEFILE");
    file.write_all(b"+").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"old new!+", "bytes after appending through the link");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'outputs_that_cannot_be_reopened_report_unable_to_reopen_and_create_nothing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let missing = dir.path().join("missing");
    let sub = dir.path().join("subdirectory");
    let plain = dir.path().join("plain");
    let read_only = dir.path().join("read-only");
    let dangling = dir.path().join("dangling");
    let dangling_target = dir.path().join("dangling-target");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    ::std::os::unix::fs::symlink(&dangling_target, &dangling).unwrap();
    let settings = settings_for(&input, None);
    let entries = listing(dir.path());
    let text = failed(call(&settings, &missing, false), "missing output, not new");
    ::std::assert_eq!(text, REOPEN, "missing output: error text");
    let others: [(&str, OsString); 4] = [
        ("directory", sub.clone().into_os_string()),
        ("name below a regular file", plain.join("x").into_os_string()),
        ("mode 0444 file", read_only.clone().into_os_string()),
        ("dangling symbolic link", dangling.clone().into_os_string()),
    ];
    for (label, output) in &others {
        ::std::assert_eq!(failed(call(&settings, output, false), label), REOPEN, "{label}: error text");
    }
    ::std::assert_eq!(failed(call(&settings, "", false), "empty name"), REOPEN, "empty name: error text");
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "mode 0444 file bytes");
    ::std::assert_eq!(::std::fs::read(&plain).unwrap(), b"plain bytes", "plain file bytes");
    ::std::assert!(::std::fs::symlink_metadata(&dangling_target).is_err(), "dangling target not created");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'outputs_naming_the_input_are_refused_in_both_modes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let hard = dir.path().join("hard-link");
    let absolute = dir.path().join("absolute-link");
    let relative = dir.path().join("relative-link");
    let sub = dir.path().join("sub");
    ::std::fs::write(&input, b"never truncate this input").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    ::std::os::unix::fs::symlink(&input, &absolute).unwrap();
    ::std::os::unix::fs::symlink("input", &relative).unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    let dotdot = sub.join("..").join("input");
    let settings = settings_for(&input, None);
    let before = identity(&input);
    let entries = listing(dir.path());
    let text = failed(call(&settings, &input, true), "output is the input path, new");
    ::std::assert_eq!(text, OVERWRITE, "output is the input path, new: error text");
    for (label, alias) in [
        ("output is the input path", &input),
        ("hard link", &hard),
        ("absolute symbolic link", &absolute),
        ("relative symbolic link", &relative),
        ("sub/../input spelling", &dotdot),
    ] {
        for is_new in [true, false] {
            let label = ::std::format!("{label}, is_new {is_new}");
            ::std::assert_eq!(failed(call(&settings, alias, is_new), &label), OVERWRITE, "{label}: error text");
            ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"never truncate this input", "{label}: input bytes");
            ::std::assert_eq!(identity(&input), before, "{label}: input identity");
            ::std::assert_eq!(listing(dir.path()), entries, "{label}: directory entries");
        }
    }
    let through_link = settings_for(&relative, None);
    ::std::assert_eq!(failed(call(&through_link, &hard, true), "input is a link to the output's file"), OVERWRITE,
        "input is a link to the output's file: error text");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"never truncate this input", "input bytes");
    ''',
    'filter_outputs_naming_the_input_are_refused_before_the_command_runs': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let hard = dir.path().join("hard-link");
    let link = dir.path().join("symbolic-link");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::hard_link(&input, &hard).unwrap();
    ::std::os::unix::fs::symlink(&input, &link).unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let settings = settings_for(&input, Some("echo ran > \"$FILE.ran\"; cat > /dev/null"));
    let entries = listing(dir.path());
    let text = failed(call(&settings, &input, true), "filter, output is the input path, new");
    ::std::assert_eq!(text, OVERWRITE, "filter, output is the input path, new: error text");
    for (label, alias, is_new) in [
        ("filter, output is the input path, not new", &input, false),
        ("filter, hard link, new", &hard, true),
        ("filter, symbolic link, not new", &link, false),
    ] {
        ::std::assert_eq!(failed(call(&settings, alias, is_new), label), OVERWRITE, "{label}: error text");
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'filter_mode_runs_the_command_with_file_naming_the_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let output = dir.path().join("filtered");
    let later = dir.path().join("filtered-later");
    let existing = dir.path().join("existing");
    ::std::fs::write(&input, b"input bytes").unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "previous FILE value");
    let settings = settings_for(&input, Some("cat > \"$FILE\""));
    let entries = listing(dir.path());
    let result = call(&settings, &output, true);
    let file_variable = ::std::env::var_os("FILE");
    let mut writer = filtered(result, "filter, new output");
    ::std::assert_eq!(file_variable, Some(OsString::from("previous FILE value")), "FILE after the call");
    writer.write_all(b"through the filter").unwrap();
    writer.flush().unwrap();
    ::std::mem::drop(writer);
    ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"through the filter", "filtered output bytes");
    ::std::assert_eq!(listing(dir.path()), with_entry(entries, "filtered"), "directory entries");
    let mut writer = filtered(call(&settings, &later, false), "filter, missing output, not new");
    writer.write_all(b"later bytes").unwrap();
    ::std::mem::drop(writer);
    ::std::assert_eq!(::std::fs::read(&later).unwrap(), b"later bytes", "filter, missing output, not new: bytes");
    ::std::fs::write(&existing, b"kept ").unwrap();
    let appending = settings_for(&input, Some("cat >> \"$FILE\""));
    let mut writer = filtered(call(&appending, &existing, true), "appending filter, existing output, new");
    writer.write_all(b"appended").unwrap();
    ::std::mem::drop(writer);
    ::std::assert_eq!(::std::fs::read(&existing).unwrap(), b"kept appended", "appending filter, existing output: bytes");
    ::std::assert_eq!(::std::env::var_os("FILE"), Some(OsString::from("previous FILE value")), "FILE at the end");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'dash_input_compares_standard_input_with_the_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let hard = dir.path().join("target-hard-link");
    let other = dir.path().join("other");
    ::std::fs::write(&target, b"standard input bytes").unwrap();
    ::std::fs::hard_link(&target, &hard).unwrap();
    let settings = settings_for("-", None);
    let reader = File::open(&target).unwrap();
    let null = File::open("/dev/null").unwrap();
    let _stdin = StdinGuard::set(reader.as_raw_fd());
    let text = failed(call(&settings, &target, true), "output is standard input, new");
    ::std::assert_eq!(text, OVERWRITE, "output is standard input, new: error text");
    ::std::assert_eq!(failed(call(&settings, &hard, false), "output is a hard link of standard input, not new"), OVERWRITE,
        "output is a hard link of standard input, not new: error text");
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"standard input bytes", "standard input file bytes");
    let file = opened(call(&settings, &other, true), "output unrelated to standard input");
    ::std::assert_eq!(file_identity(&file), identity(&other), "unrelated output: handle identity");
    ::std::assert_eq!(::std::fs::metadata(&other).unwrap().len(), 0, "unrelated output: length");
    let result = {
        let _null_stdin = StdinGuard::set(null.as_raw_fd());
        call(&settings, "/dev/null", true)
    };
    ::std::assert_eq!(failed(result, "standard input /dev/null, output /dev/null"), OVERWRITE,
        "standard input /dev/null, output /dev/null: error text");
    ''',
    'inputs_that_cannot_be_examined_do_not_prevent_writing': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let output = dir.path().join("output");
    let locked = dir.path().join("locked");
    let plain = dir.path().join("plain");
    ::std::fs::create_dir(&locked).unwrap();
    ::std::fs::write(locked.join("input"), b"locked input").unwrap();
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::write(&output, b"stale output").unwrap();
    let mut settings = settings_for(dir.path().join("missing-input"), None);
    let file = opened(call(&settings, &output, true), "missing input, new");
    ::std::assert_eq!(file.metadata().unwrap().len(), 0, "missing input, new: output length");
    ::std::assert_eq!(file_identity(&file), identity(&output), "missing input, new: handle identity");
    ::std::mem::drop(file);
    ::std::assert!(::std::fs::symlink_metadata(dir.path().join("missing-input")).is_err(), "missing input not created");
    let _mode = ModeGuard::set(&locked, 0o000);
    let inputs: [(&str, OsString); 4] = [
        ("missing input", dir.path().join("missing-input").into_os_string()),
        ("input below a mode 0000 directory", locked.join("input").into_os_string()),
        ("empty input name", OsString::new()),
        ("input below a regular file", plain.join("x").into_os_string()),
    ];
    for (label, input) in &inputs {
        settings.input = input.clone();
        ::std::fs::write(&output, b"stale output").unwrap();
        let file = opened(call(&settings, &output, true), label);
        ::std::assert_eq!(::std::fs::metadata(&output).unwrap().len(), 0, "{label}, new: output length");
        ::std::assert_eq!(status_flags(&file), libc::O_WRONLY, "{label}, new: F_GETFL without O_LARGEFILE");
        ::std::mem::drop(file);
        ::std::fs::write(&output, b"kept").unwrap();
        let mut file = opened(call(&settings, &output, false), label);
        file.write_all(b"+").unwrap();
        ::std::mem::drop(file);
        ::std::assert_eq!(::std::fs::read(&output).unwrap(), b"kept+", "{label}, not new: output bytes");
    }
    ''',
    'open_failures_name_the_quoted_output': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let missing_parent = dir.path().join("missing-parent").join("output");
    let sub = dir.path().join("subdirectory");
    let plain = dir.path().join("plain");
    let read_only = dir.path().join("read-only");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::create_dir(&sub).unwrap();
    ::std::fs::write(&plain, b"plain bytes").unwrap();
    ::std::fs::write(&read_only, b"read-only bytes").unwrap();
    set_mode(&read_only, 0o444);
    let settings = settings_for(&input, None);
    let entries = listing(dir.path());
    let text = failed(call(&settings, &missing_parent, true), "missing parent, new");
    ::std::assert_eq!(text, quoted_error(&missing_parent, "No such file or directory"), "missing parent: error text");
    let below_plain = plain.join("output");
    for (label, output, strerror) in [
        ("directory", &sub, "Is a directory"),
        ("name below a regular file", &below_plain, "Not a directory"),
        ("mode 0444 file", &read_only, "Permission denied"),
    ] {
        ::std::assert_eq!(failed(call(&settings, output, true), label), quoted_error(output, strerror), "{label}: error text");
    }
    ::std::assert_eq!(listing(dir.path()), entries, "directory entries");
    ::std::assert_eq!(listing(&sub), Vec::<OsString>::new(), "subdirectory entries");
    ::std::assert_eq!(::std::fs::read(&read_only).unwrap(), b"read-only bytes", "mode 0444 file bytes");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'localized_refusals_quote_the_output_name': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let alias = dir.path().join("out link");
    let missing = dir.path().join("missing output");
    ::std::fs::write(&input, b"localized input").unwrap();
    ::std::os::unix::fs::symlink(&input, &alias).unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _lang = EnvGuard::set("LANG", "en-US.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let settings = settings_for(&input, None);
    let filter_settings = settings_for(&input, Some("cat > /dev/null"));
    let result = call(&settings, &alias, true);
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let overwrite = ::std::format!("{} would overwrite input; aborting", alias.as_os_str().quote());
    ::std::assert_eq!(failed(result, "localized, link to the input, new"), overwrite, "localized, link to the input, new: error text");
    ::std::assert_eq!(failed(call(&filter_settings, &alias, false), "localized, filter, link to the input, not new"), overwrite,
        "localized, filter, link to the input, not new: error text");
    ::std::assert_eq!(failed(call(&settings, &missing, false), "localized, missing output, not new"),
        ::std::format!("unable to re-open {}; aborting", missing.as_os_str().quote()), "localized, missing output, not new: error text");
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"localized input", "input bytes");
    ''',
    'relative_names_resolve_against_the_current_directory': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::write(dir.path().join("in"), b"relative input").unwrap();
    ::std::fs::create_dir(dir.path().join("sub")).unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    let settings = settings_for("in", None);
    let text = failed(call(&settings, "./sub/../in", true), "input in, output ./sub/../in");
    ::std::assert_eq!(text, OVERWRITE, "input in, output ./sub/../in: error text");
    let file = opened(call(&settings, "out", true), "output out");
    ::std::assert_eq!(file_identity(&file), identity(dir.path().join("out")), "output out: handle identity");
    let file = opened(call(&settings, "-", true), "output named -");
    let metadata = ::std::fs::symlink_metadata(dir.path().join("-")).unwrap();
    ::std::assert!(metadata.is_file(), "output named -: regular file");
    ::std::assert_eq!(metadata.len(), 0, "output named -: length");
    ::std::assert_eq!(file_identity(&file), identity(dir.path().join("-")), "output named -: handle identity");
    ::std::mem::drop(file);
    ::std::fs::write(dir.path().join("-"), b"dash").unwrap();
    let mut file = opened(call(&settings, "-", false), "output named -, not new");
    file.write_all(b"!").unwrap();
    ::std::mem::drop(file);
    ::std::assert_eq!(::std::fs::read(dir.path().join("-")).unwrap(), b"dash!", "output named -, not new: bytes");
    ::std::assert_eq!(::std::fs::read(dir.path().join("in")).unwrap(), b"relative input", "input bytes");
    ''',
    'calls_leave_descriptors_umask_cwd_environment_and_exit_code_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _umask = UmaskGuard::set(0o027);
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let input = dir.path().join("input");
    let existing = dir.path().join("existing");
    let missing = dir.path().join("missing-parent").join("output");
    ::std::fs::write(&input, b"input bytes").unwrap();
    ::std::fs::write(&existing, b"existing bytes").unwrap();
    let settings = settings_for(&input, None);
    let filter_settings = settings_for(&input, Some("cat > \"$FILE\""));
    let before = ProcessSnapshot::take();
    let file = opened(call(&settings, dir.path().join("new-output"), true), "new output");
    ::std::mem::drop(file);
    before.assert_unchanged("new output");
    let file = opened(call(&settings, &existing, false), "existing output, not new");
    ::std::mem::drop(file);
    before.assert_unchanged("existing output, not new");
    ::std::assert_eq!(failed(call(&settings, &input, true), "same file"), OVERWRITE, "same file: error text");
    before.assert_unchanged("same file");
    ::std::assert_eq!(failed(call(&settings, &missing, false), "missing output, not new"), REOPEN, "missing output, not new: error text");
    before.assert_unchanged("missing output, not new");
    ::std::assert_eq!(failed(call(&settings, &missing, true), "missing parent, new"),
        quoted_error(&missing, "No such file or directory"), "missing parent, new: error text");
    before.assert_unchanged("missing parent, new");
    let writer = filtered(call(&filter_settings, dir.path().join("filtered"), true), "filter");
    ::std::mem::drop(writer);
    before.assert_unchanged("filter");
    ::std::assert_eq!(::std::fs::read(dir.path().join("filtered")).unwrap(), b"", "filtered output bytes");
    ''',
}
