"""Supplemental cases for uu_dd::parseargs::conversion_mode."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 23551
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::conversion_tables::{ASCII_TO_EBCDIC, ASCII_TO_IBM, EBCDIC_TO_ASCII};

/// Record sizes from zero to the largest usize.
const SIZES: [usize; 12] = [
    0, 1, 2, 3, 80, 512, 4096, 65_535, 65_536, 0x0123_4567_89ab_cdef, usize::MAX - 1, usize::MAX,
];

/// The four (is_ascii, is_sync) pairs.
const FLAG_PAIRS: [(bool, bool); 4] = [(false, false), (false, true), (true, false), (true, true)];

/// A leaked table that maps byte `i` to `i * 7 + seed`, wrapping.
fn built(seed: u8) -> &'static ConversionTable {
    let mut table = [0u8; 256];
    for (index, byte) in table.iter_mut().enumerate() {
        *byte = (index as u8).wrapping_mul(7).wrapping_add(seed);
    }
    ::std::boxed::Box::leak(::std::boxed::Box::new(table))
}

/// Three of dd's tables and two built here, each with different contents.
fn tables() -> [&'static ConversionTable; 5] {
    [&EBCDIC_TO_ASCII, &ASCII_TO_EBCDIC, &ASCII_TO_IBM, built(0x5a), built(0xa5)]
}

fn table_text(table: &ConversionTable) -> String {
    ::std::format!("table {:02x?}.. at {:p}", &table[..4], table)
}

fn block_text(block: Option<Block>) -> String {
    match block {
        None => String::from("None"),
        Some(Block::Block(cbs)) => ::std::format!("Some(Block({cbs}))"),
        Some(Block::Unblock(cbs)) => ::std::format!("Some(Unblock({cbs}))"),
    }
}

fn mode_text(mode: &Option<ConversionMode>) -> String {
    match mode {
        None => String::from("None"),
        Some(ConversionMode::ConvertOnly(table)) => ::std::format!("Some(ConvertOnly({}))", table_text(table)),
        Some(ConversionMode::BlockOnly(cbs, sync)) => ::std::format!("Some(BlockOnly({cbs}, {sync}))"),
        Some(ConversionMode::UnblockOnly(cbs)) => ::std::format!("Some(UnblockOnly({cbs}))"),
        Some(ConversionMode::BlockThenConvert(table, cbs, sync)) =>
            ::std::format!("Some(BlockThenConvert({}, {cbs}, {sync}))", table_text(table)),
        Some(ConversionMode::ConvertThenBlock(table, cbs, sync)) =>
            ::std::format!("Some(ConvertThenBlock({}, {cbs}, {sync}))", table_text(table)),
        Some(ConversionMode::UnblockThenConvert(table, cbs)) =>
            ::std::format!("Some(UnblockThenConvert({}, {cbs}))", table_text(table)),
        Some(ConversionMode::ConvertThenUnblock(table, cbs)) =>
            ::std::format!("Some(ConvertThenUnblock({}, {cbs}))", table_text(table)),
    }
}

/// The address of the table a mode carries, if it carries one.
fn carried(mode: &ConversionMode) -> Option<*const ConversionTable> {
    match *mode {
        ConversionMode::ConvertOnly(table)
        | ConversionMode::BlockThenConvert(table, _, _)
        | ConversionMode::ConvertThenBlock(table, _, _)
        | ConversionMode::UnblockThenConvert(table, _)
        | ConversionMode::ConvertThenUnblock(table, _) => Some(::std::ptr::from_ref(table)),
        ConversionMode::BlockOnly(..) | ConversionMode::UnblockOnly(_) => None,
    }
}

/// Calls conversion_mode; requires `expected`, with any table in it at the address of the given table.
fn check(table: Option<&'static ConversionTable>, block: Option<Block>, is_ascii: bool, is_sync: bool,
         expected: Option<ConversionMode>) {
    let mode = conversion_mode(table, block, is_ascii, is_sync);
    let call = || ::std::format!("conversion_mode({}, {}, {is_ascii}, {is_sync})",
        table.map_or_else(|| String::from("None"), |table| ::std::format!("Some({})", table_text(table))),
        block_text(block));
    ::std::assert!(mode == expected, "{} returned {}; expected {}", call(), mode_text(&mode), mode_text(&expected));
    ::std::assert_eq!(mode.as_ref().and_then(carried), expected.as_ref().and_then(carried),
        "{}: address of the returned table", call());
}
'''
CASES = {
    'a_table_without_records_is_convert_only_for_every_flag_pair': r'''
    for table in tables() {
        for (is_ascii, is_sync) in FLAG_PAIRS {
            check(Some(table), None, is_ascii, is_sync, Some(ConversionMode::ConvertOnly(table)));
        }
    }
    ''',
    'block_records_with_an_ascii_table_convert_then_block_and_keep_sync': r'''
    for table in tables() {
        for cbs in SIZES {
            for is_sync in [false, true] {
                check(Some(table), Some(Block::Block(cbs)), true, is_sync,
                    Some(ConversionMode::ConvertThenBlock(table, cbs, is_sync)));
            }
        }
    }
    ''',
    'block_records_with_another_table_block_then_convert_and_keep_sync': r'''
    for table in tables() {
        for cbs in SIZES {
            for is_sync in [false, true] {
                check(Some(table), Some(Block::Block(cbs)), false, is_sync,
                    Some(ConversionMode::BlockThenConvert(table, cbs, is_sync)));
            }
        }
    }
    ''',
    'unblock_records_with_an_ascii_table_convert_then_unblock_ignoring_sync': r'''
    for table in tables() {
        for cbs in SIZES {
            for is_sync in [false, true] {
                check(Some(table), Some(Block::Unblock(cbs)), true, is_sync,
                    Some(ConversionMode::ConvertThenUnblock(table, cbs)));
            }
        }
    }
    ''',
    'unblock_records_with_another_table_unblock_then_convert_ignoring_sync': r'''
    for table in tables() {
        for cbs in SIZES {
            for is_sync in [false, true] {
                check(Some(table), Some(Block::Unblock(cbs)), false, is_sync,
                    Some(ConversionMode::UnblockThenConvert(table, cbs)));
            }
        }
    }
    ''',
    'block_records_without_a_table_keep_the_size_and_sync_for_either_ascii_flag': r'''
    for cbs in SIZES {
        for (is_ascii, is_sync) in FLAG_PAIRS {
            check(None, Some(Block::Block(cbs)), is_ascii, is_sync, Some(ConversionMode::BlockOnly(cbs, is_sync)));
        }
    }
    ''',
    'unblock_records_without_a_table_keep_the_size_for_every_flag_pair': r'''
    for cbs in SIZES {
        for (is_ascii, is_sync) in FLAG_PAIRS {
            check(None, Some(Block::Unblock(cbs)), is_ascii, is_sync, Some(ConversionMode::UnblockOnly(cbs)));
        }
    }
    ''',
    'no_table_and_no_records_is_none_for_every_flag_pair': r'''
    for (is_ascii, is_sync) in FLAG_PAIRS {
        check(None, None, is_ascii, is_sync, None);
    }
    let table = built(0x11);
    for (is_ascii, is_sync) in FLAG_PAIRS {
        check(Some(table), None, is_ascii, is_sync, Some(ConversionMode::ConvertOnly(table)));
        check(None, None, is_ascii, is_sync, None);
        check(None, Some(Block::Unblock(9)), is_ascii, is_sync, Some(ConversionMode::UnblockOnly(9)));
        check(None, None, is_ascii, is_sync, None);
    }
    ''',
    'equal_tables_at_different_addresses_are_returned_as_given': r'''
    let first = built(0x33);
    let second = built(0x33);
    for table in [first, second, first] {
        for cbs in [0, 80, usize::MAX] {
            for is_sync in [false, true] {
                check(Some(table), None, false, is_sync, Some(ConversionMode::ConvertOnly(table)));
                check(Some(table), Some(Block::Block(cbs)), true, is_sync,
                    Some(ConversionMode::ConvertThenBlock(table, cbs, is_sync)));
                check(Some(table), Some(Block::Block(cbs)), false, is_sync,
                    Some(ConversionMode::BlockThenConvert(table, cbs, is_sync)));
                check(Some(table), Some(Block::Unblock(cbs)), true, is_sync,
                    Some(ConversionMode::ConvertThenUnblock(table, cbs)));
                check(Some(table), Some(Block::Unblock(cbs)), false, is_sync,
                    Some(ConversionMode::UnblockThenConvert(table, cbs)));
            }
        }
    }
    ::std::assert!(first == second && !::std::ptr::eq(first, second),
        "the two built tables have equal contents at different addresses");
    ''',
    'validate_reports_the_mode_for_its_conversion_and_cbs': r'''
    let cases = [
        ("conv=ascii", ConvFlags { ascii: true, ..ConvFlags::default() }, None,
            Some(ConversionMode::ConvertOnly(&EBCDIC_TO_ASCII))),
        ("conv=ascii cbs=4", ConvFlags { ascii: true, ..ConvFlags::default() }, Some(4),
            Some(ConversionMode::ConvertThenUnblock(&EBCDIC_TO_ASCII, 4))),
        ("conv=ascii,block cbs=4", ConvFlags { ascii: true, block: true, ..ConvFlags::default() }, Some(4),
            Some(ConversionMode::ConvertThenUnblock(&EBCDIC_TO_ASCII, 4))),
        ("conv=ascii,sync cbs=10", ConvFlags { ascii: true, sync: true, ..ConvFlags::default() }, Some(10),
            Some(ConversionMode::ConvertThenUnblock(&EBCDIC_TO_ASCII, 10))),
        ("conv=ebcdic", ConvFlags { ebcdic: true, ..ConvFlags::default() }, None,
            Some(ConversionMode::ConvertOnly(&ASCII_TO_EBCDIC))),
        ("conv=ebcdic cbs=80", ConvFlags { ebcdic: true, ..ConvFlags::default() }, Some(80),
            Some(ConversionMode::BlockThenConvert(&ASCII_TO_EBCDIC, 80, false))),
        ("conv=ebcdic,unblock cbs=80", ConvFlags { ebcdic: true, unblock: true, ..ConvFlags::default() }, Some(80),
            Some(ConversionMode::BlockThenConvert(&ASCII_TO_EBCDIC, 80, false))),
        ("conv=ebcdic,sync cbs=80", ConvFlags { ebcdic: true, sync: true, ..ConvFlags::default() }, Some(80),
            Some(ConversionMode::BlockThenConvert(&ASCII_TO_EBCDIC, 80, true))),
        ("conv=ibm", ConvFlags { ibm: true, ..ConvFlags::default() }, None,
            Some(ConversionMode::ConvertOnly(&ASCII_TO_IBM))),
        ("conv=ibm,sync cbs=1", ConvFlags { ibm: true, sync: true, ..ConvFlags::default() }, Some(1),
            Some(ConversionMode::BlockThenConvert(&ASCII_TO_IBM, 1, true))),
        ("conv=block cbs=7", ConvFlags { block: true, ..ConvFlags::default() }, Some(7),
            Some(ConversionMode::BlockOnly(7, false))),
        ("conv=block,sync cbs=7", ConvFlags { block: true, sync: true, ..ConvFlags::default() }, Some(7),
            Some(ConversionMode::BlockOnly(7, true))),
        ("conv=unblock cbs=3", ConvFlags { unblock: true, ..ConvFlags::default() }, Some(3),
            Some(ConversionMode::UnblockOnly(3))),
        ("conv=unblock,sync cbs=3", ConvFlags { unblock: true, sync: true, ..ConvFlags::default() }, Some(3),
            Some(ConversionMode::UnblockOnly(3))),
        ("cbs=5", ConvFlags::default(), Some(5), None),
        ("conv=sync,swab,noerror", ConvFlags { sync: true, swab: true, noerror: true, ..ConvFlags::default() }, None, None),
        ("no operands", ConvFlags::default(), None, None),
    ];
    for (label, conv, cbs, expected) in cases {
        let parser = Parser { conv, cbs, is_conv_specified: true, ..Parser::default() };
        let settings = parser.validate().unwrap_or_else(|error| ::std::panic!("{label}: validate returned {error:?}"));
        ::std::assert!(settings.iconv.mode == expected, "{label}: validate's conversion mode {}; expected {}",
            mode_text(&settings.iconv.mode), mode_text(&expected));
    }
    ''',
}
