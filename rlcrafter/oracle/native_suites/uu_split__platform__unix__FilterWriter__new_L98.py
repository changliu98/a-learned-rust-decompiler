"""Supplemental cases for uu_split::platform::unix::FilterWriter::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 2735
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::io::{ErrorKind, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use ::std::path::{Path, PathBuf};
use ::std::process::ExitStatus;
use ::uucore::libc;

const PRINT_ZERO: &str = "printf '%s' \"$0\" > \"$FILE\"";
const PRINT_FILE: &str = "printf '%s' \"$FILE\" > \"$FILE\"";

/// Sets or removes one environment variable until dropped, then restores its previous state.
struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: impl AsRef<OsStr>) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::set_var(key, value) };
        Self { key, previous }
    }

    fn unset(key: &'static str) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::remove_var(key) };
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

/// Makes a directory the current directory until dropped.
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

fn started(result: ::std::io::Result<FilterWriter>, label: &str) -> FilterWriter {
    match result {
        Ok(writer) => writer,
        Err(error) => ::std::panic!("{label}: returned the error {error}"),
    }
}

fn spawn_error(result: ::std::io::Result<FilterWriter>, label: &str) -> ::std::io::Error {
    match result {
        Ok(_) => ::std::panic!("{label}: returned a writer"),
        Err(error) => error,
    }
}

fn assert_spawn_error(error: &::std::io::Error, errno: Option<i32>, kind: ErrorKind, text: &str, label: &str) {
    ::std::assert_eq!(error.raw_os_error(), errno, "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

/// Closes the shell stdin and waits for the shell process.
fn finish(writer: &mut FilterWriter) -> ExitStatus {
    ::std::mem::drop(writer.shell_process.stdin.take());
    writer.shell_process.wait().unwrap()
}

/// Closes the shell stdin, requires exit status 0 and returns the bytes at `path`.
fn output_of(mut writer: FilterWriter, path: &Path, label: &str) -> Vec<u8> {
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "{label}: shell exit status");
    match ::std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) => ::std::panic!("{label}: reading {}: {error}", path.display()),
    }
}

fn identity(path: impl AsRef<Path>) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn shown(bytes: &[u8]) -> String {
    if bytes.len() <= 300 {
        bytes.escape_ascii().to_string()
    } else {
        ::std::format!("<{} bytes starting \"{}\">", bytes.len(), bytes[..48].escape_ascii())
    }
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\"; expected \"{}\"", shown(actual), shown(expected));
}
'''
CASES = {
    'runs_the_command_with_dash_c_and_file_set_to_the_output_path': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::unset("FILE");
    let path = dir.path().join("x-aa");
    let result = FilterWriter::new("printf '%s|%s|%s' \"$0\" \"$#\" \"$FILE\" > \"$FILE\"", path.as_os_str());
    let writer = started(result, "new");
    ::std::assert!(writer.shell_process.stdin.is_some(), "shell stdin handle");
    ::std::assert!(writer.shell_process.stdout.is_none(), "shell stdout handle");
    ::std::assert!(writer.shell_process.stderr.is_none(), "shell stderr handle");
    ::std::assert_eq!(::std::env::var_os("FILE"), None, "FILE after the call");
    let expected = [b"/bin/sh|0|".as_slice(), path.as_os_str().as_bytes()].concat();
    assert_bytes(&output_of(writer, &path, "command"), &expected, "$0|$#|$FILE of the command");
    ''',
    'restores_the_previous_file_value_after_spawning': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let previous = OsStr::from_bytes(b"previous \xff value");
    let _file = EnvGuard::set("FILE", previous);
    let path = dir.path().join("x-ab");
    let writer = started(FilterWriter::new(PRINT_FILE, path.as_os_str()), "new");
    ::std::assert_eq!(::std::env::var_os("FILE").as_deref(), Some(previous), "FILE after the call");
    assert_bytes(&output_of(writer, &path, "command"), path.as_os_str().as_bytes(), "FILE seen by the command");
    ''',
    'unset_shell_runs_bin_sh': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::unset("SHELL");
    let path = dir.path().join("x-aa");
    let writer = started(FilterWriter::new(PRINT_ZERO, path.as_os_str()), "new");
    ::std::assert_eq!(::std::env::var_os("SHELL"), None, "SHELL after the call");
    assert_bytes(&output_of(writer, &path, "command"), b"/bin/sh", "$0 of the command");
    ''',
    'shell_value_is_the_program_name_verbatim': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for (index, spelling) in ["/bin//sh", "/bin/./sh"].into_iter().enumerate() {
        let _shell = EnvGuard::set("SHELL", spelling);
        let path = dir.path().join(::std::format!("x-a{index}"));
        let writer = started(FilterWriter::new(PRINT_ZERO, path.as_os_str()), spelling);
        assert_bytes(&output_of(writer, &path, spelling), spelling.as_bytes(),
            &::std::format!("$0 of the command with SHELL={spelling}"));
    }
    ''',
    'relative_shell_value_is_looked_up_on_path': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _path = EnvGuard::set("PATH", "/usr/bin:/bin");
    let _shell = EnvGuard::set("SHELL", "sh");
    let path = dir.path().join("x-aa");
    let writer = started(FilterWriter::new(PRINT_ZERO, path.as_os_str()), "new");
    assert_bytes(&output_of(writer, &path, "command"), b"sh", "$0 of the command");
    ''',
    'non_unicode_shell_value_falls_back_to_bin_sh': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let value = OsStr::from_bytes(b"/bin/sh\xff");
    let _shell = EnvGuard::set("SHELL", value);
    let path = dir.path().join("x-aa");
    let writer = started(FilterWriter::new(PRINT_ZERO, path.as_os_str()), "new");
    ::std::assert_eq!(::std::env::var_os("SHELL").as_deref(), Some(value), "SHELL after the call");
    assert_bytes(&output_of(writer, &path, "command"), b"/bin/sh", "$0 of the command");
    ''',
    'non_utf8_output_path_reaches_file_byte_for_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let path = dir.path().join(OsStr::from_bytes(b"x-\xff\xfe a"));
    let writer = started(FilterWriter::new(PRINT_FILE, path.as_os_str()), "new");
    assert_bytes(&output_of(writer, &path, "command"), path.as_os_str().as_bytes(), "FILE seen by the command");
    ''',
    'empty_output_path_sets_file_to_the_empty_string': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "before");
    let _cwd = CwdGuard::enter(dir.path());
    let result = FilterWriter::new("printf '%s:%s' \"${FILE+set}\" \"${#FILE}\" > report", OsStr::new(""));
    let writer = started(result, "new");
    ::std::assert_eq!(::std::env::var_os("FILE").as_deref(), Some(OsStr::new("before")), "FILE after the call");
    assert_bytes(&output_of(writer, &dir.path().join("report"), "command"), b"set:0", "FILE state seen by the command");
    ''',
    'command_text_is_passed_as_one_argument': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let path = dir.path().join("x-aa");
    let command = "printf '%s\\n' 'one two' \"three\" > \"$FILE\"\nprintf 'tail;' >> \"$FILE\"";
    let writer = started(FilterWriter::new(command, path.as_os_str()), "new");
    assert_bytes(&output_of(writer, &path, "command"), b"one two\nthree\ntail;", "bytes the command wrote");
    ''',
    'shell_command_line_is_the_shell_dash_c_and_the_command': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let path = dir.path().join("x-aa");
    let command = "cat /proc/$$/cmdline > \"$FILE\"; exit 0";
    let writer = started(FilterWriter::new(command, path.as_os_str()), "new");
    let expected = [b"/bin/sh\0-c\0".as_slice(), command.as_bytes(), b"\0".as_slice()].concat();
    assert_bytes(&output_of(writer, &path, "command"), &expected, "command line of the shell process");
    ''',
    'shell_reads_a_pipe_from_the_writer_and_inherits_stdout_stderr_and_cwd': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let path = dir.path().join("x-aa");
    let command = "read -r line; printf '%s' \"$line\" > \"$FILE\"";
    let mut writer = started(FilterWriter::new(command, path.as_os_str()), "new");
    let process = ::std::format!("/proc/{}", writer.shell_process.id());
    let Some(stdin_fd) = writer.shell_process.stdin.as_ref().map(|stdin| stdin.as_raw_fd()) else {
        ::std::panic!("no shell stdin handle");
    };
    ::std::assert!(::std::fs::metadata(::std::format!("{process}/fd/0")).unwrap().file_type().is_fifo(),
        "shell descriptor 0 is a pipe");
    ::std::assert_eq!(identity(::std::format!("{process}/fd/0")), identity(::std::format!("/proc/self/fd/{stdin_fd}")),
        "shell descriptor 0 and the writer's stdin handle");
    ::std::assert_eq!(identity(::std::format!("{process}/fd/1")), identity("/proc/self/fd/1"), "shell descriptor 1");
    ::std::assert_eq!(identity(::std::format!("{process}/fd/2")), identity("/proc/self/fd/2"), "shell descriptor 2");
    ::std::assert_eq!(identity(::std::format!("{process}/cwd")), identity("."), "shell working directory");
    let sent = writer.shell_process.stdin.as_mut()
        .map(|stdin| stdin.write_all(b"ping\nignored\n").map_err(|error| error.to_string()));
    ::std::assert_eq!(sent, Some(Ok(())), "lines sent to the shell stdin");
    assert_bytes(&output_of(writer, &path, "command"), b"ping", "line the command read from its stdin");
    ''',
    'shell_environment_is_the_parent_environment_with_file_set': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::set("FILE", "parent value");
    let _extra = EnvGuard::set("RLCRAFTER_FILTER_ENVIRONMENT", OsStr::from_bytes(b"inherited \xff value"));
    let path = dir.path().join("x-aa");
    let before: Vec<(OsString, OsString)> = ::std::env::vars_os().collect();
    let writer = started(FilterWriter::new("cat /proc/$$/environ > \"$FILE\"; exit 0", path.as_os_str()), "new");
    ::std::assert_eq!(::std::env::var_os("FILE").as_deref(), Some(OsStr::new("parent value")), "FILE after the call");
    let environ = output_of(writer, &path, "command");
    let mut actual: Vec<&[u8]> = environ.split(|byte| *byte == 0).filter(|entry| !entry.is_empty()).collect();
    actual.sort_unstable();
    let mut expected: Vec<Vec<u8>> = before.iter().filter(|(key, _)| key != "FILE")
        .map(|(key, value)| [key.as_bytes(), b"=".as_slice(), value.as_bytes()].concat()).collect();
    expected.push([b"FILE=".as_slice(), path.as_os_str().as_bytes()].concat());
    expected.sort_unstable();
    ::std::assert_eq!(actual.len(), expected.len(), "number of environment entries of the shell");
    for (index, (have, want)) in actual.iter().zip(&expected).enumerate() {
        assert_bytes(have, want, &::std::format!("sorted environment entry {index} of the shell"));
    }
    ''',
    'missing_shell_program_returns_not_found_and_restores_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", dir.path().join("missing-shell"));
    let _file = EnvGuard::set("FILE", "kept value");
    let path = dir.path().join("x-aa");
    let error = spawn_error(FilterWriter::new("printf x > \"$FILE\"", path.as_os_str()), "missing shell");
    assert_spawn_error(&error, Some(libc::ENOENT), ErrorKind::NotFound, "No such file or directory (os error 2)",
        "missing shell");
    ::std::assert_eq!(::std::env::var_os("FILE").as_deref(), Some(OsStr::new("kept value")), "FILE after the call");
    ::std::assert!(::std::fs::symlink_metadata(&path).is_err(), "output path after the call");
    ''',
    'shell_that_cannot_be_executed_returns_permission_denied': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let plain = dir.path().join("plain-file");
    ::std::fs::write(&plain, b"exit 0\n").unwrap();
    ::std::fs::set_permissions(&plain, ::std::fs::Permissions::from_mode(0o644)).unwrap();
    let _file = EnvGuard::unset("FILE");
    let path = dir.path().join("x-aa");
    for (label, shell) in [("directory as SHELL", dir.path()), ("mode 0644 file as SHELL", plain.as_path())] {
        let _shell = EnvGuard::set("SHELL", shell);
        let error = spawn_error(FilterWriter::new("printf x > \"$FILE\"", path.as_os_str()), label);
        assert_spawn_error(&error, Some(libc::EACCES), ErrorKind::PermissionDenied, "Permission denied (os error 13)",
            label);
        ::std::assert_eq!(::std::env::var_os("FILE"), None, "{label}: FILE after the call");
    }
    ::std::assert!(::std::fs::symlink_metadata(&path).is_err(), "output path after the calls");
    ''',
    'empty_shell_value_returns_not_found': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "");
    let _file = EnvGuard::set("FILE", "kept value");
    let path = dir.path().join("x-aa");
    let error = spawn_error(FilterWriter::new("printf x > \"$FILE\"", path.as_os_str()), "empty SHELL");
    assert_spawn_error(&error, Some(libc::ENOENT), ErrorKind::NotFound, "No such file or directory (os error 2)",
        "empty SHELL");
    ::std::assert_eq!(::std::env::var_os("FILE").as_deref(), Some(OsStr::new("kept value")), "FILE after the call");
    ::std::assert!(::std::fs::symlink_metadata(&path).is_err(), "output path after the call");
    ''',
    'nul_byte_in_the_command_returns_invalid_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let _file = EnvGuard::unset("FILE");
    let path = dir.path().join("x-aa");
    let error = spawn_error(FilterWriter::new("printf x > \"$FILE\"\0; exit 1", path.as_os_str()), "NUL in the command");
    assert_spawn_error(&error, None, ErrorKind::InvalidInput, "nul byte found in provided data", "NUL in the command");
    ::std::assert_eq!(::std::env::var_os("FILE"), None, "FILE after the call");
    ::std::assert!(::std::fs::symlink_metadata(&path).is_err(), "output path after the call");
    ''',
    'empty_command_starts_a_shell_that_exits_zero': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    let path = dir.path().join("x-aa");
    let mut writer = started(FilterWriter::new("", path.as_os_str()), "empty command");
    ::std::assert!(writer.shell_process.stdin.is_some(), "shell stdin handle");
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    ::std::assert!(::std::fs::symlink_metadata(&path).is_err(), "output path after the shell exited");
    ''',
}
