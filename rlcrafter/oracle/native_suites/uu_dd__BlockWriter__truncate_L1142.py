"""Supplemental cases for uu_dd::BlockWriter::truncate."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 39971
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsString;
use ::std::fs::{File, OpenOptions};
use ::std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::fs::MetadataExt;
use ::std::path::Path;

type Wrap = for<'s> fn(Dest, &'s Settings) -> BlockWriter<'s>;

fn unbuffered<'s>(dst: Dest, settings: &'s Settings) -> BlockWriter<'s> {
    BlockWriter::Unbuffered(Output { dst, settings })
}

fn buffered<'s>(dst: Dest, settings: &'s Settings) -> BlockWriter<'s> {
    BlockWriter::Buffered(BufferedOutput::new(Output { dst, settings }).unwrap())
}

const WRITERS: [(&str, Wrap); 2] = [("unbuffered", unbuffered), ("buffered", buffered)];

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

fn stat(stat: &WriteStat) -> (u64, u64, u128) {
    (stat.writes_complete, stat.writes_partial, stat.bytes_total)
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
    'both_writers_cut_a_regular_file_at_its_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let path = dir.path().join(name);
        let sibling = dir.path().join(::std::format!("{name}-sibling"));
        let file = write_only(&path, b"0123456789");
        ::std::fs::hard_link(&path, &sibling).unwrap();
        let mut probe = shared(&file);
        let before = identity(&path);
        let mut writer = wrap(Dest::File(file, Density::Dense), &settings);
        let descriptors = open_fd_count();
        let scenarios: [(u64, &[u8]); 5] = [
            (10, b"0123456789"), (6, b"012345"), (6, b"012345"), (2, b"01"), (0, b""),
        ];
        for (position, expected) in scenarios {
            place(&mut probe, position);
            let result = writer.truncate();
            let label = ::std::format!("{name} writer over a 10-byte file at offset {position}");
            ok(result, &label);
            ::std::assert_eq!(contents(&path), expected, "{label}: bytes");
            ::std::assert_eq!(contents(&sibling), expected, "{label}: bytes through the hard link");
            ::std::assert_eq!(offset(&mut probe), position, "{label}: offset after the call");
            ::std::assert_eq!(identity(&path), before, "{label}: identity");
            ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors");
        }
    }
    ''',
    'both_writers_extend_the_file_to_an_offset_past_the_end': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let path = dir.path().join(name);
        let file = write_only(&path, b"abc");
        let mut probe = shared(&file);
        let mut writer = wrap(Dest::File(file, Density::Sparse), &settings);
        place(&mut probe, 7);
        let first = writer.truncate();
        let after_first = contents(&path);
        place(&mut probe, 9);
        let second = writer.truncate();
        ok(first, &::std::format!("{name} writer over a 3-byte file at offset 7"));
        ::std::assert_eq!(after_first, b"abc\0\0\0\0", "{name} writer over a 3-byte file at offset 7: bytes");
        ok(second, &::std::format!("{name} writer over a 7-byte file at offset 9"));
        ::std::assert_eq!(contents(&path), b"abc\0\0\0\0\0\0", "{name} writer over a 7-byte file at offset 9: bytes");
        ::std::assert_eq!(offset(&mut probe), 9, "{name} writer: offset after the calls");
        probe.write_all(b"Z").unwrap();
        ::std::assert_eq!(contents(&path), b"abc\0\0\0\0\0\0Z", "{name} writer: bytes after a write through the shared descriptor");
    }
    ''',
    'buffered_cut_keeps_the_pending_partial_block_for_the_flush': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    let path = dir.path().join("output");
    let file = write_only(&path, b"stale stale stale");
    let mut probe = shared(&file);
    let mut writer = buffered(Dest::File(file, Density::Dense), &settings);
    let written = writer.write_blocks(b"abcdef").unwrap();
    let result = writer.truncate();
    let after_cut = contents(&path);
    let cut_offset = offset(&mut probe);
    let flushed = writer.flush().unwrap();
    let after_flush = contents(&path);
    let again = writer.truncate();
    ok(result, "obs=4 buffered writer with 4 bytes written and 2 pending");
    ::std::assert_eq!(stat(&written), (1, 0, 4), "write_blocks statistics");
    ::std::assert_eq!(after_cut, b"abcd", "bytes after the call");
    ::std::assert_eq!(cut_offset, 4, "offset after the call");
    ::std::assert_eq!(stat(&flushed), (0, 1, 2), "flush statistics after the call");
    ::std::assert_eq!(after_flush, b"abcdef", "bytes after the flush");
    ok(again, "obs=4 buffered writer after the flush");
    ::std::assert_eq!(contents(&path), b"abcdef", "bytes after a second call");
    ::std::assert_eq!(offset(&mut probe), 6, "offset after a second call");
    ''',
    'cut_with_only_pending_bytes_differs_between_the_writers': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 8, ..Settings::default() };
    let buffered_path = dir.path().join("buffered");
    let unbuffered_path = dir.path().join("unbuffered");
    let buffered_file = write_only(&buffered_path, b"0123456789");
    let unbuffered_file = write_only(&unbuffered_path, b"0123456789");
    let mut buffered_probe = shared(&buffered_file);
    let mut unbuffered_probe = shared(&unbuffered_file);
    let mut buffered_writer = buffered(Dest::File(buffered_file, Density::Dense), &settings);
    let mut unbuffered_writer = unbuffered(Dest::File(unbuffered_file, Density::Dense), &settings);
    let buffered_written = buffered_writer.write_blocks(b"abc").unwrap();
    let unbuffered_written = unbuffered_writer.write_blocks(b"abc").unwrap();
    let buffered_result = buffered_writer.truncate();
    let unbuffered_result = unbuffered_writer.truncate();
    let buffered_cut = contents(&buffered_path);
    let unbuffered_cut = contents(&unbuffered_path);
    let buffered_flushed = buffered_writer.flush().unwrap();
    let unbuffered_flushed = unbuffered_writer.flush().unwrap();
    ok(buffered_result, "obs=8 buffered writer with 3 pending bytes");
    ok(unbuffered_result, "obs=8 unbuffered writer after a 3-byte partial block");
    ::std::assert_eq!(stat(&buffered_written), (0, 0, 0), "buffered write_blocks statistics");
    ::std::assert_eq!(stat(&unbuffered_written), (0, 1, 3), "unbuffered write_blocks statistics");
    ::std::assert_eq!(buffered_cut, b"", "buffered writer: bytes after the call");
    ::std::assert_eq!(unbuffered_cut, b"abc", "unbuffered writer: bytes after the call");
    ::std::assert_eq!(stat(&buffered_flushed), (0, 1, 3), "buffered flush statistics");
    ::std::assert_eq!(stat(&unbuffered_flushed), (0, 0, 0), "unbuffered flush statistics");
    ::std::assert_eq!(contents(&buffered_path), b"abc", "buffered writer: bytes after the flush");
    ::std::assert_eq!(contents(&unbuffered_path), b"abc", "unbuffered writer: bytes after the flush");
    ::std::assert_eq!(offset(&mut buffered_probe), 3, "buffered writer: offset after the flush");
    ::std::assert_eq!(offset(&mut unbuffered_probe), 3, "unbuffered writer: offset after the flush");
    ''',
    'both_writers_report_invalid_argument_for_a_read_only_regular_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let path = dir.path().join(name);
        let file = read_only(&path, b"read-only bytes");
        let mut probe = shared(&file);
        let mut writer = wrap(Dest::File(file, Density::Dense), &settings);
        for position in [5u64, 15, 0] {
            place(&mut probe, position);
            let result = writer.truncate();
            let label = ::std::format!("{name} writer over a read-only descriptor of a 15-byte file at offset {position}");
            os_error(result, ::libc::EINVAL, ErrorKind::InvalidInput, "Invalid argument (os error 22)", &label);
            ::std::assert_eq!(contents(&path), b"read-only bytes", "{label}: bytes");
            ::std::assert_eq!(offset(&mut probe), position, "{label}: offset");
        }
    }
    ''',
    'both_writers_report_illegal_seek_for_a_pipe': r'''
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let (mut reader, pipe_writer) = ::std::io::pipe().unwrap();
        set_nonblocking(reader.as_raw_fd());
        set_nonblocking(pipe_writer.as_raw_fd());
        let mut writer = wrap(Dest::File(File::from(OwnedFd::from(pipe_writer)), Density::Dense), &settings);
        let descriptors = open_fd_count();
        let result = writer.truncate();
        let label = ::std::format!("{name} writer over a pipe");
        os_error(result, ::libc::ESPIPE, ErrorKind::NotSeekable, "Illegal seek (os error 29)", &label);
        ::std::assert_eq!(open_fd_count(), descriptors, "{label}: open descriptors after the call");
        let mut byte = [0u8; 1];
        ::std::assert_eq!(reader.read(&mut byte).map_err(|error| error.kind()).err(), Some(ErrorKind::WouldBlock),
            "{label}: pipe while the writer is open");
        ::std::mem::drop(writer);
        ::std::assert_eq!(reader.read(&mut byte).ok(), Some(0), "{label}: pipe after the writer is dropped");
    }
    ''',
    'both_writers_report_sealed_size_changes': r'''
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let sealed = sealed_memfd(b"sealed content", ::libc::F_SEAL_SHRINK | ::libc::F_SEAL_GROW);
        let mut probe = shared(&sealed);
        let mut writer = wrap(Dest::File(sealed, Density::Dense), &settings);
        for (position, refused) in [(3u64, true), (14, false), (20, true)] {
            place(&mut probe, position);
            let result = writer.truncate();
            let label = ::std::format!("{name} writer over a 14-byte file sealed against resizing at offset {position}");
            if refused {
                os_error(result, ::libc::EPERM, ErrorKind::PermissionDenied, "Operation not permitted (os error 1)", &label);
            } else {
                ok(result, &label);
            }
            ::std::assert_eq!(probe.metadata().unwrap().len(), 14, "{label}: length");
            ::std::assert_eq!(offset(&mut probe), position, "{label}: offset");
        }
        ::std::assert_eq!(memfd_contents(&mut probe), b"sealed content", "{name} writer: sealed bytes");
    }
    ''',
    'both_writers_hide_set_len_failures_on_non_regular_files': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    let sub = dir.path().join("sub");
    ::std::fs::create_dir(&sub).unwrap();
    ::std::fs::write(sub.join("entry"), b"entry bytes").unwrap();
    for (name, wrap) in WRITERS {
        let mut directory_writer = wrap(Dest::File(File::open(&sub).unwrap(), Density::Dense), &settings);
        let directory_result = directory_writer.truncate();
        let null = OpenOptions::new().write(true).open("/dev/null").unwrap();
        let mut null_writer = wrap(Dest::File(null, Density::Sparse), &settings);
        let null_result = null_writer.truncate();
        ok(directory_result, &::std::format!("{name} writer over a directory descriptor"));
        ok(null_result, &::std::format!("{name} writer over /dev/null"));
        ::std::assert_eq!(listing(&sub), [OsString::from("entry")], "{name} writer: directory entries");
        ::std::assert_eq!(contents(&sub.join("entry")), b"entry bytes", "{name} writer: entry bytes");
    }
    ''',
    'both_writers_leave_destinations_other_than_files_untouched': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings { obs: 4, ..Settings::default() };
    for (name, wrap) in WRITERS {
        let stdout_path = dir.path().join(::std::format!("{name}-stdout"));
        let fifo_path = dir.path().join(::std::format!("{name}-fifo"));
        let stdout_file = write_only(&stdout_path, b"standard output bytes");
        let fifo_file = write_only(&fifo_path, b"named pipe bytes");
        let mut stdout_probe = shared(&stdout_file);
        let mut fifo_probe = shared(&fifo_file);
        place(&mut stdout_probe, 3);
        place(&mut fifo_probe, 5);
        let descriptors = open_fd_count();
        let mut stdout_writer = wrap(Dest::Stdout(stdout_file), &settings);
        let stdout_result = stdout_writer.truncate();
        let mut fifo_writer = wrap(Dest::Fifo(fifo_file), &settings);
        let fifo_result = fifo_writer.truncate();
        let mut sink_writer = wrap(Dest::Sink, &settings);
        let sink_result = sink_writer.truncate();
        ok(stdout_result, &::std::format!("{name} writer over Dest::Stdout of a 21-byte file at offset 3"));
        ok(fifo_result, &::std::format!("{name} writer over Dest::Fifo of a 16-byte file at offset 5"));
        ok(sink_result, &::std::format!("{name} writer over Dest::Sink"));
        ::std::assert_eq!(contents(&stdout_path), b"standard output bytes", "{name} writer: Dest::Stdout bytes");
        ::std::assert_eq!(contents(&fifo_path), b"named pipe bytes", "{name} writer: Dest::Fifo bytes");
        ::std::assert_eq!(offset(&mut stdout_probe), 3, "{name} writer: Dest::Stdout offset");
        ::std::assert_eq!(offset(&mut fifo_probe), 5, "{name} writer: Dest::Fifo offset");
        ::std::assert_eq!(open_fd_count(), descriptors, "{name} writer: open descriptors");
    }
    ''',
    'both_writers_ignore_the_settings_and_the_density': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = Settings {
        seek: 2,
        obs: 3,
        oconv: OConvFlags { notrunc: true, sparse: true, ..OConvFlags::default() },
        buffered: false,
        ..Settings::default()
    };
    for (name, wrap) in WRITERS {
        let densities = [("sparse", Density::Sparse), ("dense", Density::Dense)];
        for (density_name, density) in densities {
            let path = dir.path().join(::std::format!("{name}-{density_name}"));
            let file = write_only(&path, b"0123456789");
            let mut probe = shared(&file);
            place(&mut probe, 6);
            let mut writer = wrap(Dest::File(file, density), &settings);
            let result = writer.truncate();
            let label = ::std::format!("{name} writer over a {density_name} 10-byte file at offset 6 with notrunc and seek=2 settings");
            ok(result, &label);
            ::std::assert_eq!(contents(&path), b"012345", "{label}: bytes");
            ::std::assert_eq!(offset(&mut probe), 6, "{label}: offset");
        }
    }
    ''',
}
