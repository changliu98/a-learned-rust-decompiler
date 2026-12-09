"""Supplemental cases for uu_dd::Output::truncate."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 38658
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsString;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::MetadataExt;
use ::std::path::Path;

fn output(dst: Dest, settings: &Settings) -> Output<'_> {
    Output { dst, settings }
}

fn kind(dst: &Dest) -> &'static str {
    match dst {
        Dest::File(_, Density::Sparse) => "Dest::File, sparse",
        Dest::File(_, Density::Dense) => "Dest::File, dense",
        Dest::Stdout(_) => "Dest::Stdout",
        Dest::Fifo(_) => "Dest::Fifo",
        Dest::Sink => "Dest::Sink",
    }
}

fn write_only(path: &Path, bytes: &[u8]) -> File {
    ::std::fs::write(path, bytes).unwrap();
    OpenOptions::new().write(true).open(path).unwrap()
}

fn read_only(path: &Path, bytes: &[u8]) -> File {
    ::std::fs::write(path, bytes).unwrap();
    File::open(path).unwrap()
}

/// A second descriptor on the same open file description, so it shares the offset.
fn shared(file: &File) -> File {
    file.try_clone().unwrap()
}

fn place(file: &mut File, offset: u64) {
    file.seek(SeekFrom::Start(offset)).unwrap();
}

fn offset(file: &mut File) -> u64 {
    file.stream_position().unwrap()
}

fn ok(result: ::std::io::Result<()>, label: &str) {
    if let Err(error) = result {
        ::std::panic!("{label}: returned Err({error})");
    }
}

fn os_error(result: ::std::io::Result<()>, errno: i32, kind: ErrorKind, text: &str, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(errno), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
}

fn contents(path: &Path) -> Vec<u8> {
    ::std::fs::read(path).unwrap()
}

fn identity(path: &Path) -> (u64, u64) {
    let metadata = ::std::fs::metadata(path).unwrap();
    (metadata.dev(), metadata.ino())
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn listing(dir: &Path) -> Vec<OsString> {
    let mut names: Vec<OsString> = ::std::fs::read_dir(dir).unwrap()
        .map(|entry| entry.unwrap().file_name()).collect();
    names.sort();
    names
}

fn sealed_memfd(bytes: &[u8], seals: i32) -> File {
    let fd = unsafe { ::libc::memfd_create(c"rlcrafter-sealed".as_ptr(), ::libc::MFD_ALLOW_SEALING | ::libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    ::std::assert_eq!(unsafe { ::libc::fcntl(fd, ::libc::F_ADD_SEALS, seals) }, 0, "F_ADD_SEALS");
    file
}

fn memfd_contents(file: &mut File) -> Vec<u8> {
    file.seek(SeekFrom::Start(0)).unwrap();
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).unwrap();
    bytes
}

fn set_nonblocking(fd: i32) {
    let flags = unsafe { ::libc::fcntl(fd, ::libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL");
    ::std::assert_eq!(unsafe { ::libc::fcntl(fd, ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0, "F_SETFL");
}
'''
CASES = {
    'regular_file_is_cut_at_the_stream_position': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let path = dir.path().join("output");
    let sibling = dir.path().join("sibling");
    let file = write_only(&path, b"0123456789");
    ::std::fs::hard_link(&path, &sibling).unwrap();
    let mut probe = shared(&file);
    let before = identity(&path);
    let descriptors = open_fd_count();
    let mut out = output(Dest::File(file, Density::Dense), &settings);
    let scenarios: [(u64, &[u8]); 5] = [
        (10, b"0123456789"), (7, b"0123456"), (7, b"0123456"), (3, b"012"), (0, b""),
    ];
    for (position, expected) in scenarios {
        place(&mut probe, position);
        let result = out.truncate();
        let label = ::std::format!("10-byte file, offset {position}");
        ok(result, &label);
        ::std::assert_eq!(contents(&path), expected, "{label}: bytes");
        ::std::assert_eq!(contents(&sibling), expected, "{label}: bytes through the hard link");
        ::std::assert_eq!(offset(&mut probe), position, "{label}: offset after the call");
        ::std::assert_eq!(identity(&path), before, "{label}: identity");
        ::std::assert_eq!(::std::fs::metadata(&path).unwrap().nlink(), 2, "{label}: links");
        ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors");
    }
    ::std::assert_eq!(kind(&out.dst), "Dest::File, dense", "destination after the calls");
    probe.write_all(b"XY").unwrap();
    ::std::assert_eq!(contents(&path), b"XY", "bytes after a write through the shared descriptor");
    ''',
    'offsets_past_the_end_extend_the_file_with_zero_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let path = dir.path().join("output");
    let file = write_only(&path, b"abc");
    let mut probe = shared(&file);
    let mut out = output(Dest::File(file, Density::Dense), &settings);
    place(&mut probe, 8);
    let first = out.truncate();
    let after_first = contents(&path);
    place(&mut probe, 12);
    let second = out.truncate();
    ok(first, "3-byte file, offset 8");
    ::std::assert_eq!(after_first, b"abc\0\0\0\0\0", "3-byte file, offset 8: bytes");
    ok(second, "8-byte file, offset 12");
    ::std::assert_eq!(contents(&path), b"abc\0\0\0\0\0\0\0\0\0", "8-byte file, offset 12: bytes");
    ::std::assert_eq!(offset(&mut probe), 12, "offset after the calls");
    probe.write_all(b"Z").unwrap();
    ::std::assert_eq!(contents(&path), b"abc\0\0\0\0\0\0\0\0\0Z", "bytes after a write through the shared descriptor");
    let empty_path = dir.path().join("empty");
    let empty = write_only(&empty_path, b"");
    let mut empty_probe = shared(&empty);
    let mut empty_out = output(Dest::File(empty, Density::Sparse), &settings);
    place(&mut empty_probe, 5);
    let result = empty_out.truncate();
    ok(result, "empty sparse file, offset 5");
    ::std::assert_eq!(contents(&empty_path), b"\0\0\0\0\0", "empty sparse file, offset 5: bytes");
    ::std::assert_eq!(offset(&mut empty_probe), 5, "empty sparse file, offset 5: offset");
    ''',
    'the_cut_ignores_the_settings_and_the_density': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings {
        seek: 2,
        obs: 4,
        oconv: OConvFlags { notrunc: true, sparse: true, ..OConvFlags::default() },
        buffered: true,
        ..Settings::default()
    };
    let densities = [("sparse", Density::Sparse, "Dest::File, sparse"), ("dense", Density::Dense, "Dest::File, dense")];
    for (name, density, expected_kind) in densities {
        let path = dir.path().join(name);
        let file = write_only(&path, b"0123456789");
        let mut probe = shared(&file);
        place(&mut probe, 6);
        let mut out = output(Dest::File(file, density), &settings);
        let result = out.truncate();
        let label = ::std::format!("{name} destination with notrunc, seek=2 and obs=4 settings at offset 6");
        ok(result, &label);
        ::std::assert_eq!(contents(&path), b"012345", "{label}: bytes");
        ::std::assert_eq!(offset(&mut probe), 6, "{label}: offset");
        ::std::assert!(::std::ptr::eq(out.settings, &settings), "{label}: settings reference");
        ::std::assert_eq!(kind(&out.dst), expected_kind, "{label}: destination after the call");
    }
    ''',
    'read_only_regular_file_reports_invalid_argument': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let path = dir.path().join("read-only");
    let file = read_only(&path, b"read-only bytes");
    let mut probe = shared(&file);
    let mut out = output(Dest::File(file, Density::Dense), &settings);
    for position in [4u64, 15, 20, 0] {
        place(&mut probe, position);
        let result = out.truncate();
        let label = ::std::format!("read-only descriptor of a 15-byte file at offset {position}");
        os_error(result, ::libc::EINVAL, ErrorKind::InvalidInput, "Invalid argument (os error 22)", &label);
        ::std::assert_eq!(contents(&path), b"read-only bytes", "{label}: bytes");
        ::std::assert_eq!(offset(&mut probe), position, "{label}: offset");
        ::std::assert_eq!(kind(&out.dst), "Dest::File, dense", "{label}: destination after the call");
    }
    ''',
    'sealed_regular_file_reports_operation_not_permitted_for_size_changes': r'''
    let settings = Settings::default();
    let sealed = sealed_memfd(b"sealed content", ::libc::F_SEAL_SHRINK | ::libc::F_SEAL_GROW);
    let mut probe = shared(&sealed);
    let mut out = output(Dest::File(sealed, Density::Dense), &settings);
    for (position, refused) in [(5u64, true), (14, false), (20, true), (0, true)] {
        place(&mut probe, position);
        let result = out.truncate();
        let label = ::std::format!("14-byte file sealed against shrinking and growing at offset {position}");
        if refused {
            os_error(result, ::libc::EPERM, ErrorKind::PermissionDenied, "Operation not permitted (os error 1)", &label);
        } else {
            ok(result, &label);
        }
        ::std::assert_eq!(probe.metadata().unwrap().len(), 14, "{label}: length");
        ::std::assert_eq!(offset(&mut probe), position, "{label}: offset");
    }
    ::std::assert_eq!(memfd_contents(&mut probe), b"sealed content", "bytes of the file sealed both ways");
    let shrink_only = sealed_memfd(b"abc", ::libc::F_SEAL_SHRINK);
    let mut shrink_probe = shared(&shrink_only);
    let mut shrink_out = output(Dest::File(shrink_only, Density::Dense), &settings);
    place(&mut shrink_probe, 6);
    let grown = shrink_out.truncate();
    place(&mut shrink_probe, 2);
    let shrunk = shrink_out.truncate();
    ok(grown, "3-byte file sealed against shrinking at offset 6");
    os_error(shrunk, ::libc::EPERM, ErrorKind::PermissionDenied, "Operation not permitted (os error 1)",
        "6-byte file sealed against shrinking at offset 2");
    ::std::assert_eq!(memfd_contents(&mut shrink_probe), b"abc\0\0\0", "bytes of the file sealed against shrinking");
    ''',
    'pipe_reports_illegal_seek_and_receives_no_bytes': r'''
    let settings = Settings::default();
    let (mut reader, writer) = ::std::io::pipe().unwrap();
    set_nonblocking(reader.as_raw_fd());
    set_nonblocking(writer.as_raw_fd());
    let mut out = output(Dest::File(File::from(OwnedFd::from(writer)), Density::Dense), &settings);
    let descriptors = open_fd_count();
    let result = out.truncate();
    os_error(result, ::libc::ESPIPE, ErrorKind::NotSeekable, "Illegal seek (os error 29)", "pipe");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the call");
    let mut byte = [0u8; 1];
    ::std::assert_eq!(reader.read(&mut byte).map_err(|error| error.kind()).err(), Some(ErrorKind::WouldBlock),
        "pipe while the destination is open");
    ::std::mem::drop(out);
    ::std::assert_eq!(reader.read(&mut byte).ok(), Some(0), "pipe after the destination is dropped");
    ''',
    'set_len_failures_on_non_regular_files_are_not_reported': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let sub = dir.path().join("sub");
    ::std::fs::create_dir(&sub).unwrap();
    ::std::fs::write(sub.join("entry"), b"entry bytes").unwrap();
    let mut out = output(Dest::File(File::open(&sub).unwrap(), Density::Dense), &settings);
    let result = out.truncate();
    ok(result, "directory descriptor");
    ::std::assert_eq!(listing(&sub), [OsString::from("entry")], "directory entries");
    ::std::assert_eq!(contents(&sub.join("entry")), b"entry bytes", "entry bytes");
    let null = OpenOptions::new().write(true).open("/dev/null").unwrap();
    let mut null_out = output(Dest::File(null, Density::Sparse), &settings);
    let result = null_out.truncate();
    ok(result, "/dev/null descriptor");
    ''',
    'destinations_other_than_files_are_left_untouched': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let stdout_path = dir.path().join("stdout-file");
    let fifo_path = dir.path().join("fifo-file");
    let stdout_file = write_only(&stdout_path, b"standard output bytes");
    let fifo_file = write_only(&fifo_path, b"named pipe bytes");
    let mut stdout_probe = shared(&stdout_file);
    let mut fifo_probe = shared(&fifo_file);
    place(&mut stdout_probe, 3);
    place(&mut fifo_probe, 5);
    let descriptors = open_fd_count();
    let mut stdout_out = output(Dest::Stdout(stdout_file), &settings);
    let stdout_result = stdout_out.truncate();
    let mut fifo_out = output(Dest::Fifo(fifo_file), &settings);
    let fifo_result = fifo_out.truncate();
    let mut sink_out = output(Dest::Sink, &settings);
    let sink_result = sink_out.truncate();
    ok(stdout_result, "Dest::Stdout over a 21-byte file at offset 3");
    ok(fifo_result, "Dest::Fifo over a 16-byte file at offset 5");
    ok(sink_result, "Dest::Sink");
    ::std::assert_eq!(contents(&stdout_path), b"standard output bytes", "Dest::Stdout bytes");
    ::std::assert_eq!(contents(&fifo_path), b"named pipe bytes", "Dest::Fifo bytes");
    ::std::assert_eq!(offset(&mut stdout_probe), 3, "Dest::Stdout offset");
    ::std::assert_eq!(offset(&mut fifo_probe), 5, "Dest::Fifo offset");
    ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors");
    ::std::assert_eq!(kind(&stdout_out.dst), "Dest::Stdout", "Dest::Stdout destination after the call");
    ::std::assert_eq!(kind(&fifo_out.dst), "Dest::Fifo", "Dest::Fifo destination after the call");
    ::std::assert_eq!(kind(&sink_out.dst), "Dest::Sink", "Dest::Sink destination after the call");
    ''',
    'sparse_zero_tail_becomes_part_of_the_length': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings::default();
    let empty_path = dir.path().join("empty");
    let stale_path = dir.path().join("stale");
    let mut empty_out = output(Dest::File(write_only(&empty_path, b""), Density::Sparse), &settings);
    let mut stale_out = output(Dest::File(write_only(&stale_path, b"stale stale stale"), Density::Sparse), &settings);
    let written = (empty_out.dst.write(b"abc").unwrap(), empty_out.dst.write(&[0u8; 4]).unwrap());
    let before = contents(&empty_path);
    let result = empty_out.truncate();
    let stale_written = (stale_out.dst.write(b"abc").unwrap(), stale_out.dst.write(&[0u8; 4]).unwrap());
    let stale_result = stale_out.truncate();
    ok(result, "empty file after 3 bytes and a skipped 4-byte zero block");
    ::std::assert_eq!(written, (3, 4), "bytes accepted by the sparse destination");
    ::std::assert_eq!(before, b"abc", "bytes before the call");
    ::std::assert_eq!(contents(&empty_path), b"abc\0\0\0\0", "bytes after the call");
    ok(stale_result, "17-byte file after 3 bytes and a skipped 4-byte zero block");
    ::std::assert_eq!(stale_written, (3, 4), "bytes accepted by the sparse destination over the 17-byte file");
    ::std::assert_eq!(contents(&stale_path), b"abcle s", "17-byte file bytes after the call");
    ''',
}
