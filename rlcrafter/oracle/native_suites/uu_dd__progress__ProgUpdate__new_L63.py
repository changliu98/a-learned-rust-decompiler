"""Supplemental cases for uu_dd::progress::ProgUpdate::new."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 1713
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::time::Duration;

/// Read complete, partial, truncated and bytes; write complete, partial and bytes; duration.
type Fields = (u64, u64, u32, u64, u64, u64, u128, Duration);

fn read_stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

fn write_stat(complete: u64, partial: u64, bytes: u128) -> WriteStat {
    WriteStat { writes_complete: complete, writes_partial: partial, bytes_total: bytes }
}

fn fields(update: &ProgUpdate) -> Fields {
    let (read, write) = (&update.read_stat, &update.write_stat);
    (read.reads_complete, read.reads_partial, read.records_truncated, read.bytes_total,
     write.writes_complete, write.writes_partial, write.bytes_total, update.duration)
}

fn kind(update: &ProgUpdate) -> &'static str {
    match update.update_type {
        ProgUpdateType::Periodic => "Periodic",
        ProgUpdateType::Signal => "Signal",
        ProgUpdateType::Final => "Final",
    }
}

/// The next value of a fixed splitmix64 sequence.
fn next(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut value = *state;
    value = (value ^ (value >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    value = (value ^ (value >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    value ^ (value >> 31)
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
'''
CASES = {
    'zero_statistics_and_zero_duration_are_kept': r'''
    let update = ProgUpdate::new(ReadStat::default(), WriteStat::default(), Duration::ZERO, ProgUpdateType::Periodic);
    ::std::assert_eq!(fields(&update), (0, 0, 0, 0, 0, 0, 0, Duration::ZERO), "fields");
    ::std::assert_eq!(kind(&update), "Periodic", "update type");
    ''',
    'maximum_counters_and_duration_are_kept': r'''
    let update = ProgUpdate::new(read_stat(u64::MAX, u64::MAX, u32::MAX, u64::MAX),
        write_stat(u64::MAX, u64::MAX, u128::MAX), Duration::MAX, ProgUpdateType::Final);
    ::std::assert_eq!(fields(&update),
        (u64::MAX, u64::MAX, u32::MAX, u64::MAX, u64::MAX, u64::MAX, u128::MAX, Duration::MAX), "fields");
    ::std::assert_eq!(kind(&update), "Final", "update type");
    ''',
    'each_field_keeps_its_own_bit_pattern': r'''
    let update = ProgUpdate::new(
        read_stat(0x1111_1111_1111_1111, 0x2222_2222_2222_2222, 0x3333_3333, 0x4444_4444_4444_4444),
        write_stat(0x5555_5555_5555_5555, 0x6666_6666_6666_6666, 0x7777_7777_7777_7777_8888_8888_8888_8888),
        Duration::new(0x9999_9999_9999_9999, 0x2AAA_AAAA), ProgUpdateType::Signal);
    ::std::assert_eq!(fields(&update), (0x1111_1111_1111_1111, 0x2222_2222_2222_2222, 0x3333_3333,
        0x4444_4444_4444_4444, 0x5555_5555_5555_5555, 0x6666_6666_6666_6666,
        0x7777_7777_7777_7777_8888_8888_8888_8888, Duration::new(0x9999_9999_9999_9999, 0x2AAA_AAAA)),
        "first patterns");
    ::std::assert_eq!(kind(&update), "Signal", "first patterns: update type");
    let update = ProgUpdate::new(
        read_stat(0xEEEE_EEEE_EEEE_EEEE, 0xDDDD_DDDD_DDDD_DDDD, 0xCCCC_CCCC, 0xBBBB_BBBB_BBBB_BBBB),
        write_stat(0xAAAA_AAAA_AAAA_AAAA, 0x9999_9999_9999_9999, 0x8888_8888_8888_8888_7777_7777_7777_7777),
        Duration::new(0x6666_6666_6666_6666, 0x1555_5555), ProgUpdateType::Periodic);
    ::std::assert_eq!(fields(&update), (0xEEEE_EEEE_EEEE_EEEE, 0xDDDD_DDDD_DDDD_DDDD, 0xCCCC_CCCC,
        0xBBBB_BBBB_BBBB_BBBB, 0xAAAA_AAAA_AAAA_AAAA, 0x9999_9999_9999_9999,
        0x8888_8888_8888_8888_7777_7777_7777_7777, Duration::new(0x6666_6666_6666_6666, 0x1555_5555)),
        "complemented patterns");
    ::std::assert_eq!(kind(&update), "Periodic", "complemented patterns: update type");
    ''',
    'write_byte_total_keeps_all_128_bits': r'''
    let update = ProgUpdate::new(read_stat(1, 2, 3, 4), write_stat(5, 6, 1 << 64), Duration::from_secs(7),
        ProgUpdateType::Final);
    ::std::assert_eq!(fields(&update), (1, 2, 3, 4, 5, 6, 1 << 64, Duration::from_secs(7)), "2^64 bytes");
    for bytes in [(1u128 << 64) - 1, 1 << 127, (1 << 127) - 1, 0xFFFF_FFFF_FFFF_FFFF_0000_0000_0000_0000,
                  0x0000_0000_0000_0001_0000_0000_0000_0001, 0x0123_4567_89AB_CDEF_FEDC_BA98_7654_3210,
                  1 << 63, 1 << 32] {
        let update = ProgUpdate::new(read_stat(1, 2, 3, 4), write_stat(5, 6, bytes), Duration::from_secs(7),
            ProgUpdateType::Final);
        ::std::assert_eq!(fields(&update), (1, 2, 3, 4, 5, 6, bytes, Duration::from_secs(7)), "{bytes:#x} bytes");
        ::std::assert_eq!(kind(&update), "Final", "{bytes:#x} bytes: update type");
    }
    ''',
    'durations_keep_seconds_and_nanoseconds': r'''
    let update = ProgUpdate::new(ReadStat::default(), WriteStat::default(), Duration::new(0, 1), ProgUpdateType::Signal);
    ::std::assert_eq!((update.duration.as_secs(), update.duration.subsec_nanos()), (0, 1), "1 ns");
    ::std::assert_eq!(kind(&update), "Signal", "1 ns: update type");
    for (secs, nanos) in [(0u64, 999_999_999u32), (1, 0), (1, 1), (u64::MAX, 0), (u64::MAX, 999_999_999),
                          (1 << 32, 1 << 29), (18_446_744_073, 709_551_615)] {
        let duration = Duration::new(secs, nanos);
        let update = ProgUpdate::new(ReadStat::default(), WriteStat::default(), duration, ProgUpdateType::Signal);
        ::std::assert_eq!((update.duration.as_secs(), update.duration.subsec_nanos()), (secs, nanos),
            "{secs} s {nanos} ns");
        ::std::assert_eq!(fields(&update), (0, 0, 0, 0, 0, 0, 0, duration), "{secs} s {nanos} ns: fields");
    }
    ''',
    'generated_inputs_are_kept_in_every_field': r'''
    let update = ProgUpdate::new(read_stat(9, 8, 7, 6), write_stat(5, 4, 3), Duration::new(2, 1), ProgUpdateType::Signal);
    ::std::assert_eq!(fields(&update), (9, 8, 7, 6, 5, 4, 3, Duration::new(2, 1)), "first update");
    ::std::assert_eq!(kind(&update), "Signal", "first update: update type");
    let mut state = 0x0123_4567_89AB_CDEF;
    for index in 0..4096u32 {
        let read = read_stat(next(&mut state), next(&mut state), next(&mut state) as u32, next(&mut state));
        let write = write_stat(next(&mut state), next(&mut state),
            (u128::from(next(&mut state)) << 64) | u128::from(next(&mut state)));
        let duration = Duration::new(next(&mut state), (next(&mut state) % 1_000_000_000) as u32);
        let (update_type, name) = match index % 3 {
            0 => (ProgUpdateType::Periodic, "Periodic"),
            1 => (ProgUpdateType::Signal, "Signal"),
            _ => (ProgUpdateType::Final, "Final"),
        };
        let expected = (read.reads_complete, read.reads_partial, read.records_truncated, read.bytes_total,
                        write.writes_complete, write.writes_partial, write.bytes_total, duration);
        let update = ProgUpdate::new(read, write, duration, update_type);
        ::std::assert_eq!(fields(&update), expected, "generated update {index}");
        ::std::assert_eq!(kind(&update), name, "generated update {index}: update type");
    }
    ''',
    'constructed_update_writes_its_records_lines': r'''
    let localized = english();
    let update = ProgUpdate::new(read_stat(12, 34, 5, 999), write_stat(67, 89, 1 << 70), Duration::from_millis(2500),
        ProgUpdateType::Final);
    let mut out: Vec<u8> = Vec::new();
    let result = update.write_io_lines(&mut out).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "write_io_lines result");
    ::std::assert_eq!(String::from_utf8_lossy(&out), "12+34 records in\n67+89 records out\n5 truncated records\n",
        "records lines");
    ''',
    'constructed_update_writes_its_progress_line': r'''
    let localized = english();
    let update = ProgUpdate::new(read_stat(1, 2, 0, 3), write_stat(4, 5, 1_500_000), Duration::from_millis(1250),
        ProgUpdateType::Signal);
    let mut line: Vec<u8> = Vec::new();
    let result = update.write_prog_line(&mut line, false).map_err(|error| error.to_string());
    let mut rewritten: Vec<u8> = Vec::new();
    let rewrite_result = update.write_prog_line(&mut rewritten, true).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "write_prog_line result");
    ::std::assert_eq!(String::from_utf8_lossy(&line), "1500000 bytes (1.5 MB, 1.4 MiB) copied, 1.25 s, 1.2 MB/s\n",
        "progress line");
    ::std::assert_eq!(rewrite_result, Ok(()), "write_prog_line result with rewrite");
    ::std::assert_eq!(String::from_utf8_lossy(&rewritten), "\r1500000 bytes (1.5 MB, 1.4 MiB) copied, 1.25 s, 1.2 MB/s",
        "progress line with rewrite");
    ''',
    'constructed_update_writes_its_transfer_statistics': r'''
    let localized = english();
    let update = ProgUpdate::new(read_stat(u64::MAX, 7, 1, 0), write_stat(1 << 53, 0, 2), Duration::from_micros(2500),
        ProgUpdateType::Periodic);
    let mut out: Vec<u8> = Vec::new();
    let result = update.write_transfer_stats(&mut out, true).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "write_transfer_stats result");
    ::std::assert_eq!(String::from_utf8_lossy(&out),
        "\n18446744073709551615+7 records in\n9007199254740992+0 records out\n1 truncated record\n\
         2 bytes copied, 0.0025 s, 1.0 kB/s\n", "transfer statistics");
    ''',
}
