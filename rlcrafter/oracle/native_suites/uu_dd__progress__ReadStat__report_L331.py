"""Supplemental cases for uu_dd::progress::ReadStat::report."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 11231
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

fn stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

/// LANG holds `value` until dropped.
struct LangGuard(Option<::std::ffi::OsString>);

impl LangGuard {
    fn set(value: &str) -> Self {
        let previous = ::std::env::var_os("LANG");
        unsafe { ::std::env::set_var("LANG", value) };
        Self(previous)
    }
}

impl Drop for LangGuard {
    fn drop(&mut self) {
        match self.0.take() {
            Some(value) => unsafe { ::std::env::set_var("LANG", value) },
            None => unsafe { ::std::env::remove_var("LANG") },
        }
    }
}

/// Loads dd's messages for this thread with LANG=`lang`; true when that succeeded.
fn localize(lang: &str) -> bool {
    let _lang = LangGuard::set(lang);
    ::uucore::locale::setup_localization("dd").is_ok()
}

/// What `report` returns and the text it writes into an empty `Vec`.
fn reported(stat: &ReadStat) -> (::std::io::Result<()>, String) {
    let mut sink = Vec::new();
    let result = stat.report(&mut sink);
    (result, String::from_utf8_lossy(&sink).into_owned())
}

fn assert_written(outcome: (::std::io::Result<()>, String), expected: &str, label: &str) {
    let (result, written) = outcome;
    ::std::assert!(result.is_ok(), "{label}: result {result:?}");
    ::std::assert_eq!(written, expected, "{label}: written text");
}

fn closed_error() -> ::std::io::Error {
    ::std::io::Error::new(::std::io::ErrorKind::BrokenPipe, "sink closed")
}

fn no_space_error() -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(::libc::ENOSPC)
}

/// An in-memory writer. It accepts at most `chunk` bytes per call and `room` bytes in all,
/// answers `Interrupted` before every other call when `interrupt` is set, and fails each
/// call with `error()` once `room` is used up. It counts failed calls and flushes.
struct Sink {
    bytes: Vec<u8>,
    room: usize,
    chunk: usize,
    interrupt: bool,
    interrupt_next: bool,
    error: fn() -> ::std::io::Error,
    calls: usize,
    failures: usize,
    flushes: usize,
}

impl Sink {
    fn new(room: usize, chunk: usize, interrupt: bool, error: fn() -> ::std::io::Error) -> Self {
        Self { bytes: Vec::new(), room, chunk, interrupt, interrupt_next: interrupt, error, calls: 0, failures: 0, flushes: 0 }
    }
}

impl ::std::io::Write for Sink {
    fn write(&mut self, buf: &[u8]) -> ::std::io::Result<usize> {
        self.calls += 1;
        ::std::assert!(self.calls <= 100_000, "more than 100000 write calls");
        if buf.is_empty() {
            return Ok(0);
        }
        if self.interrupt_next {
            self.interrupt_next = false;
            return Err(::std::io::Error::from(::std::io::ErrorKind::Interrupted));
        }
        self.interrupt_next = self.interrupt;
        if self.room == 0 {
            self.failures += 1;
            return Err((self.error)());
        }
        let accepted = buf.len().min(self.chunk).min(self.room);
        self.bytes.extend_from_slice(&buf[..accepted]);
        self.room -= accepted;
        Ok(accepted)
    }

    fn flush(&mut self) -> ::std::io::Result<()> {
        self.flushes += 1;
        Ok(())
    }
}
'''
CASES = {
    'english_lines_for_asymmetric_counts': r'''
    let localized = localize("C");
    let first = reported(&stat(7, 0, 0, 0));
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    assert_written(first, "7+0 records in\n", "(7, 0)");
    assert_written(reported(&stat(0, 9, 0, 0)), "0+9 records in\n", "(0, 9)");
    assert_written(reported(&stat(10, 100, 0, 0)), "10+100 records in\n", "(10, 100)");
    assert_written(reported(&stat(99, 1, 0, 0)), "99+1 records in\n", "(99, 1)");
    assert_written(reported(&stat(123_456_789, 987_654_321, 0, 0)), "123456789+987654321 records in\n",
        "(123456789, 987654321)");
    ''',
    'english_lines_print_large_counts_without_digit_grouping': r'''
    let localized = localize("C");
    let first = reported(&stat(1_000_000, 65_536, 0, 0));
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    assert_written(first, "1000000+65536 records in\n", "(1000000, 65536)");
    assert_written(reported(&stat(4_294_967_296, 1_000_000_000_000, 0, 0)), "4294967296+1000000000000 records in\n",
        "(2^32, 10^12)");
    assert_written(reported(&stat(1_234_567_890_123, 4_294_967_295, 0, 0)), "1234567890123+4294967295 records in\n",
        "(1234567890123, 2^32 - 1)");
    ''',
    'english_lines_keep_counts_exact_beyond_2_pow_53': r'''
    let localized = localize("C");
    let first = reported(&stat((1 << 53) - 1, 1 << 53, 0, 0));
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    assert_written(first, "9007199254740991+9007199254740992 records in\n", "(2^53 - 1, 2^53)");
    assert_written(reported(&stat((1 << 53) + 1, (1 << 53) + 2, 0, 0)), "9007199254740993+9007199254740994 records in\n",
        "(2^53 + 1, 2^53 + 2)");
    assert_written(reported(&stat(1 << 63, 0, 0, 0)), "9223372036854775808+0 records in\n", "(2^63, 0)");
    assert_written(reported(&stat(u64::MAX, u64::MAX - 1, 0, 0)),
        "18446744073709551615+18446744073709551614 records in\n", "(u64::MAX, u64::MAX - 1)");
    ''',
    'truncations_and_bytes_do_not_appear_in_the_line': r'''
    let localized = localize("C");
    let first = reported(&stat(5, 6, u32::MAX, u64::MAX));
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    assert_written(first, "5+6 records in\n", "(5, 6, u32::MAX, u64::MAX)");
    assert_written(reported(&stat(5, 6, 0, 0)), "5+6 records in\n", "(5, 6, 0, 0)");
    assert_written(reported(&stat(0, 0, 77, 4096)), "0+0 records in\n", "(0, 0, 77, 4096)");
    ''',
    'without_localization_the_line_is_the_message_id': r'''
    let first = reported(&stat(3, 4, 5, 6));
    assert_written(first, "dd-progress-records-in\n", "(3, 4, 5, 6) without setup_localization");
    assert_written(reported(&stat(u64::MAX, 0, 0, 0)), "dd-progress-records-in\n",
        "(u64::MAX, 0, 0, 0) without setup_localization");
    assert_written(reported(&ReadStat::default()), "dd-progress-records-in\n", "default counter without setup_localization");
    ''',
    'french_catalog_line': r'''
    let localized = localize("fr_FR.UTF-8");
    let first = reported(&stat(6, 7, 0, 0));
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=fr_FR.UTF-8");
    assert_written(first, "6+7 enregistrements en entr\u{e9}e\n", "(6, 7) with LANG=fr_FR.UTF-8");
    assert_written(reported(&stat(1 << 60, 0, 0, 0)), "1152921504606846976+0 enregistrements en entr\u{e9}e\n",
        "(2^60, 0) with LANG=fr_FR.UTF-8");
    ''',
    'lines_are_appended_after_existing_bytes': r'''
    let localized = localize("C");
    let mut sink = b"existing\n".to_vec();
    let first = stat(3, 4, 0, 0).report(&mut sink);
    let second = stat(5, 0, 9, 9).report(&mut sink);
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    ::std::assert!(first.is_ok() && second.is_ok(), "results {first:?} and {second:?}");
    ::std::assert_eq!(String::from_utf8_lossy(&sink), "existing\n3+4 records in\n5+0 records in\n",
        "Vec contents after two reports");
    ''',
    'a_cursor_is_written_from_its_position': r'''
    let localized = localize("C");
    let mut inside = ::std::io::Cursor::new(::std::vec![b'.'; 24]);
    inside.set_position(3);
    let first = stat(2, 3, 0, 0).report(&mut inside);
    let mut tail = ::std::io::Cursor::new(::std::vec![b'.'; 24]);
    tail.set_position(20);
    let second = stat(2, 3, 0, 0).report(&mut tail);
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    ::std::assert!(first.is_ok() && second.is_ok(), "results {first:?} and {second:?}");
    ::std::assert_eq!(inside.position(), 18, "position after writing from position 3 of 24 dots");
    ::std::assert_eq!(String::from_utf8_lossy(inside.get_ref()), "...2+3 records in\n......",
        "24 dots written from position 3");
    ::std::assert_eq!(tail.position(), 35, "position after writing from position 20 of 24 dots");
    ::std::assert_eq!(String::from_utf8_lossy(tail.get_ref()), "....................2+3 records in\n",
        "24 dots written from position 20");
    ''',
    'writer_errors_are_returned_unchanged_after_one_attempt': r'''
    let localized = localize("C");
    let mut closed = Sink::new(0, usize::MAX, false, closed_error);
    let custom = stat(8, 9, 0, 0).report(&mut closed);
    let mut full = Sink::new(0, usize::MAX, false, no_space_error);
    let os = stat(8, 9, 0, 0).report(&mut full);
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    let custom = custom.expect_err("report into a sink that fails every write");
    ::std::assert_eq!((custom.kind(), custom.raw_os_error(), custom.to_string()),
        (::std::io::ErrorKind::BrokenPipe, None, "sink closed".to_string()), "custom error");
    ::std::assert_eq!((closed.failures, closed.bytes.len(), closed.flushes), (1, 0, 0),
        "failed calls, accepted bytes and flushes with the custom error");
    let os = os.expect_err("report into a sink that fails every write with ENOSPC");
    let expected = no_space_error();
    ::std::assert_eq!((os.kind(), os.raw_os_error(), os.to_string()),
        (expected.kind(), Some(::libc::ENOSPC), expected.to_string()), "ENOSPC error");
    ::std::assert_eq!((full.failures, full.bytes.len(), full.flushes), (1, 0, 0),
        "failed calls, accepted bytes and flushes with ENOSPC");
    ''',
    'a_full_fixed_buffer_keeps_the_leading_bytes_and_reports_write_zero': r'''
    let localized = localize("C");
    let mut short = [b'#'; 9];
    let mut cursor = ::std::io::Cursor::new(&mut short[..]);
    let short_result = stat(12, 345, 0, 0).report(&mut cursor);
    let short_position = cursor.position();
    let mut no_newline = [b'#'; 17];
    let mut cursor = ::std::io::Cursor::new(&mut no_newline[..]);
    let no_newline_result = stat(12, 345, 0, 0).report(&mut cursor);
    let no_newline_position = cursor.position();
    let mut exact = [b'#'; 18];
    let mut cursor = ::std::io::Cursor::new(&mut exact[..]);
    let exact_result = stat(12, 345, 0, 0).report(&mut cursor);
    let exact_position = cursor.position();
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    let write_zero: Result<(), (::std::io::ErrorKind, String)> =
        Err((::std::io::ErrorKind::WriteZero, "failed to write whole buffer".to_string()));
    ::std::assert_eq!(short_result.map_err(|error| (error.kind(), error.to_string())), write_zero.clone(),
        "9-byte buffer: result");
    ::std::assert_eq!((short_position, &short), (9, b"12+345 re"), "9-byte buffer: position and bytes");
    ::std::assert_eq!(no_newline_result.map_err(|error| (error.kind(), error.to_string())), write_zero,
        "17-byte buffer: result");
    ::std::assert_eq!((no_newline_position, &no_newline), (17, b"12+345 records in"), "17-byte buffer: position and bytes");
    ::std::assert_eq!(exact_result.map_err(|error| (error.kind(), error.to_string())), Ok(()), "18-byte buffer: result");
    ::std::assert_eq!((exact_position, &exact), (18, b"12+345 records in\n"), "18-byte buffer: position and bytes");
    ''',
    'short_and_interrupted_writes_deliver_the_whole_line_without_flushing': r'''
    let localized = localize("C");
    let mut sink = Sink::new(usize::MAX, 1, true, closed_error);
    let result = stat(4096, 1, 0, 0).report(&mut sink);
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    ::std::assert!(result.is_ok(), "result {result:?}");
    ::std::assert_eq!(String::from_utf8_lossy(&sink.bytes), "4096+1 records in\n",
        "bytes accepted one per call after an Interrupted answer before each");
    ::std::assert_eq!((sink.failures, sink.flushes), (0, 0), "failed calls and flushes");
    ''',
    'a_sink_that_fills_up_keeps_exactly_the_accepted_bytes': r'''
    let localized = localize("C");
    let mut outcomes = Vec::new();
    for room in [3, 14, 15, 16] {
        let mut sink = Sink::new(room, 4, false, closed_error);
        let result = stat(8, 9, 0, 0).report(&mut sink);
        outcomes.push((room, result.map_err(|error| (error.kind(), error.to_string())),
            String::from_utf8_lossy(&sink.bytes).into_owned(), sink.failures, sink.flushes));
    }
    ::std::assert!(localized, "setup_localization(\"dd\") with LANG=C");
    let closed: Result<(), (::std::io::ErrorKind, String)> =
        Err((::std::io::ErrorKind::BrokenPipe, "sink closed".to_string()));
    ::std::assert_eq!(outcomes, [
        (3, closed.clone(), "8+9".to_string(), 1, 0),
        (14, closed, "8+9 records in".to_string(), 1, 0),
        (15, Ok(()), "8+9 records in\n".to_string(), 0, 0),
        (16, Ok(()), "8+9 records in\n".to_string(), 0, 0),
    ], "(room, result, accepted bytes, failed calls, flushes) with at most 4 bytes per call");
    ''',
}
