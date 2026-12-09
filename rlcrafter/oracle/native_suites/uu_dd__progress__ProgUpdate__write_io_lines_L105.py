"""Supplemental cases for uu_dd::progress::ProgUpdate::write_io_lines."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 2121
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::time::Duration;

fn read_stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

fn write_stat(complete: u64, partial: u64, bytes: u128) -> WriteStat {
    WriteStat { writes_complete: complete, writes_partial: partial, bytes_total: bytes }
}

/// A periodic update over one second.
fn counts(read: ReadStat, write: WriteStat) -> ProgUpdate {
    ProgUpdate { read_stat: read, write_stat: write, duration: Duration::from_secs(1), update_type: ProgUpdateType::Periodic }
}

/// LANG while the dd catalogs load, restored afterwards.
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

/// Loads the English dd catalogs for this thread.
fn english() -> bool {
    let _lang = LangGuard::set("C");
    ::uucore::locale::setup_localization("dd").is_ok()
}

/// The error a full `Sink` returns.
#[derive(Debug)]
struct SinkFull;

impl ::std::fmt::Display for SinkFull {
    fn fmt(&self, formatter: &mut ::std::fmt::Formatter<'_>) -> ::std::fmt::Result {
        formatter.write_str("sink full")
    }
}

impl ::std::error::Error for SinkFull {}

fn sink_full() -> ::std::io::Error {
    ::std::io::Error::new(::std::io::ErrorKind::StorageFull, SinkFull)
}

fn broken_pipe() -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(::libc::EPIPE)
}

fn no_space() -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(::libc::ENOSPC)
}

/// Keeps the bytes it accepts: at most `chunk` per call and `capacity` in all. A call
/// with bytes to write and no room left fails with `fail()`.
struct Sink {
    bytes: Vec<u8>,
    capacity: usize,
    chunk: usize,
    fail: fn() -> ::std::io::Error,
    failed_calls: usize,
    flushes: usize,
}

impl Sink {
    fn open() -> Self {
        Self::limited(usize::MAX, usize::MAX, sink_full)
    }

    fn limited(capacity: usize, chunk: usize, fail: fn() -> ::std::io::Error) -> Self {
        Self { bytes: Vec::new(), capacity, chunk, fail, failed_calls: 0, flushes: 0 }
    }

    fn text(&self) -> String {
        String::from_utf8_lossy(&self.bytes).into_owned()
    }
}

impl ::std::io::Write for Sink {
    fn write(&mut self, buf: &[u8]) -> ::std::io::Result<usize> {
        let room = self.capacity - self.bytes.len();
        if room == 0 && !buf.is_empty() {
            self.failed_calls += 1;
            return Err((self.fail)());
        }
        let count = buf.len().min(room).min(self.chunk);
        self.bytes.extend_from_slice(&buf[..count]);
        Ok(count)
    }

    fn flush(&mut self) -> ::std::io::Result<()> {
        self.flushes += 1;
        Ok(())
    }
}

fn expect_sink_full(result: ::std::io::Result<()>, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), ::std::io::ErrorKind::StorageFull, "{label}: error kind");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert!(error.get_ref().is_some_and(|inner| inner.is::<SinkFull>()), "{label}: inner error type");
    ::std::assert_eq!(error.to_string(), "sink full", "{label}: error text");
}
'''
CASES = {
    'zero_counts_write_two_lines_and_no_truncation_line': r'''
    let localized = english();
    let mut sink = Sink::open();
    let result = counts(ReadStat::default(), WriteStat::default()).write_io_lines(&mut sink)
        .map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "result");
    ::std::assert_eq!(sink.text(), "0+0 records in\n0+0 records out\n", "output");
    ::std::assert_eq!((sink.failed_calls, sink.flushes), (0, 0), "failed writes and flushes");
    ''',
    'one_truncated_record_is_reported_in_the_singular': r'''
    let localized = english();
    let mut sink = Sink::open();
    let result = counts(read_stat(7, 0, 1, 0), write_stat(0, 9, 0)).write_io_lines(&mut sink)
        .map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "result");
    ::std::assert_eq!(sink.text(), "7+0 records in\n0+9 records out\n1 truncated record\n", "output");
    ::std::assert_eq!((sink.failed_calls, sink.flushes), (0, 0), "failed writes and flushes");
    ''',
    'truncation_counts_other_than_one_are_plural': r'''
    let localized = english();
    let mut sink = Sink::open();
    let result = counts(read_stat(3, 4, 2, 0), write_stat(5, 6, 0)).write_io_lines(&mut sink)
        .map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "2 truncated: result");
    ::std::assert_eq!(sink.text(), "3+4 records in\n5+6 records out\n2 truncated records\n", "2 truncated: output");
    for count in [11u32, 21, 101, 1_000_000, u32::MAX] {
        let mut sink = Sink::open();
        let result = counts(read_stat(3, 4, count, 0), write_stat(5, 6, 0)).write_io_lines(&mut sink)
            .map_err(|error| error.to_string());
        ::std::assert_eq!(result, Ok(()), "{count} truncated: result");
        ::std::assert_eq!(sink.text(), ::std::format!("3+4 records in\n5+6 records out\n{count} truncated records\n"),
            "{count} truncated: output");
    }
    ''',
    'counters_keep_every_digit_up_to_u64_max': r'''
    let localized = english();
    let mut sink = Sink::open();
    let result = counts(read_stat(u64::MAX, (1 << 53) + 1, 0, 0), write_stat(1 << 53, (1 << 53) - 1, 0))
        .write_io_lines(&mut sink).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "first counters: result");
    ::std::assert_eq!(sink.text(),
        "18446744073709551615+9007199254740993 records in\n9007199254740992+9007199254740991 records out\n",
        "first counters: output");
    let mut sink = Sink::open();
    let result = counts(read_stat(1_234_567, 89_012_345_678, 0, 0), write_stat(u64::MAX - 1, 0, 0))
        .write_io_lines(&mut sink).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "second counters: result");
    ::std::assert_eq!(sink.text(), "1234567+89012345678 records in\n18446744073709551614+0 records out\n",
        "second counters: output");
    ''',
    'byte_totals_duration_and_update_type_leave_the_lines_unchanged': r'''
    let localized = english();
    let expected = "5+6 records in\n7+8 records out\n";
    let update = ProgUpdate { read_stat: read_stat(5, 6, 0, u64::MAX), write_stat: write_stat(7, 8, u128::MAX),
                              duration: Duration::MAX, update_type: ProgUpdateType::Final };
    let mut sink = Sink::open();
    let result = update.write_io_lines(&mut sink).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "maximum totals: result");
    ::std::assert_eq!(sink.text(), expected, "maximum totals: output");
    for (read_bytes, written_bytes, duration, update_type) in [
        (0u64, 0u128, Duration::ZERO, ProgUpdateType::Periodic),
        (1, 1 << 100, Duration::from_nanos(1), ProgUpdateType::Signal),
        (999, 1024, Duration::from_secs(86_400), ProgUpdateType::Final),
    ] {
        let label = ::std::format!("{read_bytes} bytes read, {written_bytes} bytes written, {duration:?}");
        let update = ProgUpdate { read_stat: read_stat(5, 6, 0, read_bytes), write_stat: write_stat(7, 8, written_bytes),
                                  duration, update_type };
        let mut sink = Sink::open();
        let result = update.write_io_lines(&mut sink).map_err(|error| error.to_string());
        ::std::assert_eq!(result, Ok(()), "{label}: result");
        ::std::assert_eq!(sink.text(), expected, "{label}: output");
    }
    ''',
    'lines_are_appended_after_existing_output': r'''
    let localized = english();
    let update = counts(read_stat(1, 1, 1, 0), write_stat(2, 0, 0));
    let mut out: Vec<u8> = b"earlier output\n".to_vec();
    let first = update.write_io_lines(&mut out).map_err(|error| error.to_string());
    let second = update.write_io_lines(&mut out).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!((first, second), (Ok(()), Ok(())), "results");
    ::std::assert_eq!(String::from_utf8_lossy(&out),
        "earlier output\n1+1 records in\n2+0 records out\n1 truncated record\n\
         1+1 records in\n2+0 records out\n1 truncated record\n", "vector contents");
    ''',
    'short_writes_are_completed_without_flushing': r'''
    let localized = english();
    let update = counts(read_stat(40, 2, 6, 0), write_stat(41, 3, 0));
    let expected = "40+2 records in\n41+3 records out\n6 truncated records\n";
    let mut sink = Sink::limited(usize::MAX, 1, sink_full);
    let result = update.write_io_lines(&mut sink).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "1 byte per write: result");
    ::std::assert_eq!(sink.text(), expected, "1 byte per write: output");
    ::std::assert_eq!((sink.failed_calls, sink.flushes), (0, 0), "1 byte per write: failed writes and flushes");
    for chunk in [2usize, 3, 5, 16] {
        let mut sink = Sink::limited(usize::MAX, chunk, sink_full);
        let result = update.write_io_lines(&mut sink).map_err(|error| error.to_string());
        ::std::assert_eq!(result, Ok(()), "{chunk} bytes per write: result");
        ::std::assert_eq!(sink.text(), expected, "{chunk} bytes per write: output");
        ::std::assert_eq!((sink.failed_calls, sink.flushes), (0, 0), "{chunk} bytes per write: failed writes and flushes");
    }
    ''',
    'write_errors_stop_at_the_failing_byte': r'''
    let localized = english();
    let update = counts(read_stat(12, 3, 2, 0), write_stat(4, 56, 0));
    let expected = "12+3 records in\n4+56 records out\n2 truncated records\n";
    let mut sink = Sink::limited(0, usize::MAX, sink_full);
    let result = update.write_io_lines(&mut sink);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    expect_sink_full(result, "capacity 0");
    ::std::assert_eq!(sink.text(), "", "capacity 0: output");
    ::std::assert_eq!((sink.failed_calls, sink.flushes), (1, 0), "capacity 0: failed writes and flushes");
    for capacity in 1..expected.len() {
        let label = ::std::format!("capacity {capacity}");
        let mut sink = Sink::limited(capacity, usize::MAX, sink_full);
        let result = update.write_io_lines(&mut sink);
        expect_sink_full(result, &label);
        ::std::assert_eq!(sink.text(), &expected[..capacity], "{label}: output");
        ::std::assert_eq!((sink.failed_calls, sink.flushes), (1, 0), "{label}: failed writes and flushes");
    }
    let mut sink = Sink::limited(expected.len(), usize::MAX, sink_full);
    let result = update.write_io_lines(&mut sink).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "exact capacity: result");
    ::std::assert_eq!(sink.text(), expected, "exact capacity: output");
    ::std::assert_eq!((sink.failed_calls, sink.flushes), (0, 0), "exact capacity: failed writes and flushes");
    ''',
    'os_errors_are_returned_unchanged': r'''
    let localized = english();
    let update = counts(read_stat(8, 0, 3, 0), write_stat(8, 0, 0));
    let mut sink = Sink::limited(0, usize::MAX, broken_pipe);
    let result = update.write_io_lines(&mut sink);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result.map_err(|error| (error.raw_os_error(), error.kind())),
        Err((Some(::libc::EPIPE), ::std::io::ErrorKind::BrokenPipe)), "EPIPE at the first byte");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (String::new(), 1), "EPIPE at the first byte: output and failed writes");
    let records = "8+0 records in\n8+0 records out\n";
    let mut sink = Sink::limited(records.len(), usize::MAX, no_space);
    let result = update.write_io_lines(&mut sink);
    ::std::assert_eq!(result.map_err(|error| (error.raw_os_error(), error.kind())),
        Err((Some(::libc::ENOSPC), ::std::io::ErrorKind::StorageFull)), "ENOSPC at the truncation line");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (records.to_string(), 1),
        "ENOSPC at the truncation line: output and failed writes");
    ''',
    'without_a_localizer_the_message_ids_are_written': r'''
    let mut sink = Sink::open();
    let result = counts(read_stat(1, 2, 3, 4), write_stat(5, 6, 7)).write_io_lines(&mut sink)
        .map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "3 truncated: result");
    ::std::assert_eq!(sink.text(), "dd-progress-records-in\ndd-progress-records-out\ndd-progress-truncated-record\n",
        "3 truncated: output");
    let mut sink = Sink::open();
    let result = counts(read_stat(1, 2, 0, 4), write_stat(5, 6, 7)).write_io_lines(&mut sink)
        .map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "0 truncated: result");
    ::std::assert_eq!(sink.text(), "dd-progress-records-in\ndd-progress-records-out\n", "0 truncated: output");
    ''',
}
