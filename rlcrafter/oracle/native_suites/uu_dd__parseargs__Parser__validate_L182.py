"""Supplemental cases for uu_dd::parseargs::Parser::validate."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 5668
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{CStr, CString, OsString};

const TOO_LARGE: &str = "Value too large for defined data type";

/// The fields of `Settings`, which has no `Debug` or `PartialEq` of its own.
#[derive(Debug, PartialEq)]
struct Seen {
    infile: Option<String>,
    outfile: Option<String>,
    ibs: usize,
    obs: usize,
    skip: u64,
    seek: u64,
    count: Option<Num>,
    iconv: IConvFlags,
    iflags: IFlags,
    oconv: OConvFlags,
    oflags: OFlags,
    status: Option<StatusLevel>,
    buffered: bool,
}

fn validated(parser: Parser) -> Result<Seen, ParseError> {
    parser.validate().map(|settings| {
        let Settings { infile, outfile, ibs, obs, skip, seek, count, iconv, iflags, oconv, oflags, status, buffered } =
            settings;
        Seen { infile, outfile, ibs, obs, skip, seek, count, iconv, iflags, oconv, oflags, status, buffered }
    })
}

/// The settings of a parser with every field at its default.
fn defaults() -> Seen {
    Seen {
        infile: None,
        outfile: None,
        ibs: 512,
        obs: 512,
        skip: 0,
        seek: 0,
        count: None,
        iconv: IConvFlags { mode: None, swab: false, sync: None, noerror: false },
        iflags: IFlags::default(),
        oconv: OConvFlags::default(),
        oflags: OFlags::default(),
        status: None,
        buffered: true,
    }
}

fn with_conv(conv: ConvFlags, cbs: Option<usize>) -> Parser {
    Parser { conv, cbs, ..Parser::default() }
}

fn with_mode(mode: Option<ConversionMode>, sync: Option<u8>) -> Seen {
    Seen { iconv: IConvFlags { mode, swab: false, sync, noerror: false }, ..defaults() }
}

fn too_large(value: &str) -> ParseError {
    ParseError::InvalidNumberWithErrMsg(value.to_string(), TOO_LARGE.to_string())
}

const fn ascii_case_table(upper: bool) -> ConversionTable {
    let mut table = [0u8; 256];
    let mut index = 0;
    while index < 256 {
        let byte = index as u8;
        table[index] = if upper { byte.to_ascii_uppercase() } else { byte.to_ascii_lowercase() };
        index += 1;
    }
    table
}

static C_TO_UPPER: ConversionTable = ascii_case_table(true);
static C_TO_LOWER: ConversionTable = ascii_case_table(false);

const CONVERSION_NAMES: [&str; 4] = ["", "ascii", "ebcdic", "ibm"];
const CASE_NAMES: [&str; 3] = ["", "ucase", "lcase"];

fn conv_flags(conversion: &str, case: &str, block: bool, unblock: bool, sync: bool) -> ConvFlags {
    ConvFlags {
        ascii: conversion == "ascii",
        ebcdic: conversion == "ebcdic",
        ibm: conversion == "ibm",
        ucase: case == "ucase",
        lcase: case == "lcase",
        block,
        unblock,
        sync,
        ..ConvFlags::default()
    }
}

/// The table the original selects for one conversion and one case; the case tables are those of the C locale.
fn table(conversion: &str, case: &str) -> Option<&'static ConversionTable> {
    use crate::conversion_tables as tables;
    match (conversion, case) {
        ("", "") => None,
        ("", "ucase") => Some(&C_TO_UPPER),
        ("", "lcase") => Some(&C_TO_LOWER),
        ("ascii", "") => Some(&tables::EBCDIC_TO_ASCII),
        ("ascii", "ucase") => Some(&tables::EBCDIC_TO_ASCII_LCASE_TO_UCASE),
        ("ascii", "lcase") => Some(&tables::EBCDIC_TO_ASCII_UCASE_TO_LCASE),
        ("ebcdic", "") => Some(&tables::ASCII_TO_EBCDIC),
        ("ebcdic", "ucase") => Some(&tables::ASCII_TO_EBCDIC_LCASE_TO_UCASE),
        ("ebcdic", "lcase") => Some(&tables::ASCII_TO_EBCDIC_UCASE_TO_LCASE),
        ("ibm", "") => Some(&tables::ASCII_TO_IBM),
        ("ibm", "ucase") => Some(&tables::ASCII_TO_IBM_UCASE_TO_LCASE),
        ("ibm", "lcase") => Some(&tables::ASCII_TO_IBM_LCASE_TO_UCASE),
        _ => ::std::panic!("no table for conversion {conversion:?} and case {case:?}"),
    }
}

fn label(conversion: &str, case: &str, block: bool, unblock: bool, cbs: Option<usize>, sync: bool) -> String {
    ::std::format!("conv ascii/ebcdic/ibm={conversion:?} case={case:?} block={block} unblock={unblock} cbs={cbs:?} sync={sync}")
}

/// Sets LC_ALL=C for the case tables `validate` builds after `setlocale(LC_CTYPE, "")`;
/// restores LC_ALL and the LC_CTYPE locale when dropped.
struct CLocale {
    environment: Option<OsString>,
    ctype: CString,
}

impl CLocale {
    fn enter() -> Self {
        let current = unsafe { ::libc::setlocale(::libc::LC_CTYPE, ::std::ptr::null()) };
        ::std::assert!(!current.is_null(), "setlocale(LC_CTYPE, NULL)");
        let ctype = unsafe { CStr::from_ptr(current) }.to_owned();
        let environment = ::std::env::var_os("LC_ALL");
        unsafe { ::std::env::set_var("LC_ALL", "C") };
        Self { environment, ctype }
    }
}

impl Drop for CLocale {
    fn drop(&mut self) {
        unsafe { ::libc::setlocale(::libc::LC_CTYPE, self.ctype.as_ptr()) };
        match self.environment.take() {
            Some(value) => unsafe { ::std::env::set_var("LC_ALL", value) },
            None => unsafe { ::std::env::remove_var("LC_ALL") },
        }
    }
}
'''
CASES = {
    'conversion_and_case_select_the_table_when_cbs_is_unset': r'''
    let result = validated(with_conv(conv_flags("ibm", "ucase", false, false, false), None));
    let _locale = CLocale::enter();
    ::std::assert_eq!(result, Ok(with_mode(Some(ConversionMode::ConvertOnly(&crate::conversion_tables::ASCII_TO_IBM_UCASE_TO_LCASE)), None)),
        "conv=ibm,ucase");
    for conversion in CONVERSION_NAMES {
        for case in CASE_NAMES {
            for sync in [false, true] {
                let result = validated(with_conv(conv_flags(conversion, case, false, false, sync), None));
                let expected = with_mode(table(conversion, case).map(ConversionMode::ConvertOnly), sync.then_some(0));
                ::std::assert_eq!(result, Ok(expected), "{}", label(conversion, case, false, false, None, sync));
            }
        }
    }
    ''',
    'cbs_with_ascii_unblocks_and_with_ebcdic_or_ibm_blocks': r'''
    let result = validated(with_conv(conv_flags("ebcdic", "", false, true, true), Some(5)));
    ::std::assert_eq!(result,
        Ok(with_mode(Some(ConversionMode::BlockThenConvert(&crate::conversion_tables::ASCII_TO_EBCDIC, 5, true)), Some(b' '))),
        "conv=ebcdic,unblock,sync cbs=5");
    for conversion in ["ascii", "ebcdic", "ibm"] {
        for case in CASE_NAMES {
            for (block, unblock) in [(false, false), (true, false), (false, true), (true, true)] {
                for cbs in [1, 80, 9_223_372_036_854_775_806] {
                    for sync in [false, true] {
                        let result = validated(with_conv(conv_flags(conversion, case, block, unblock, sync), Some(cbs)));
                        let ct = table(conversion, case).unwrap();
                        let mode = if conversion == "ascii" {
                            ConversionMode::ConvertThenUnblock(ct, cbs)
                        } else {
                            ConversionMode::BlockThenConvert(ct, cbs, sync)
                        };
                        ::std::assert_eq!(result, Ok(with_mode(Some(mode), sync.then_some(b' '))),
                            "{}", label(conversion, case, block, unblock, Some(cbs), sync));
                    }
                }
            }
        }
    }
    ''',
    'cbs_without_a_conversion_follows_block_and_unblock': r'''
    let result = validated(with_conv(conv_flags("", "", true, true, false), Some(4)));
    let _locale = CLocale::enter();
    ::std::assert_eq!(result, Err(ParseError::MultipleBlockUnblock), "conv=block,unblock cbs=4");
    for case in CASE_NAMES {
        for cbs in [1, 4, 9_223_372_036_854_775_806] {
            for sync in [false, true] {
                let ct = table("", case);
                let result = validated(with_conv(conv_flags("", case, false, false, sync), Some(cbs)));
                ::std::assert_eq!(result, Ok(with_mode(ct.map(ConversionMode::ConvertOnly), sync.then_some(0))),
                    "{}", label("", case, false, false, Some(cbs), sync));
                let result = validated(with_conv(conv_flags("", case, true, false, sync), Some(cbs)));
                let mode = match ct {
                    None => ConversionMode::BlockOnly(cbs, sync),
                    Some(ct) => ConversionMode::BlockThenConvert(ct, cbs, sync),
                };
                ::std::assert_eq!(result, Ok(with_mode(Some(mode), sync.then_some(b' '))),
                    "{}", label("", case, true, false, Some(cbs), sync));
                let result = validated(with_conv(conv_flags("", case, false, true, sync), Some(cbs)));
                let mode = match ct {
                    None => ConversionMode::UnblockOnly(cbs),
                    Some(ct) => ConversionMode::UnblockThenConvert(ct, cbs),
                };
                ::std::assert_eq!(result, Ok(with_mode(Some(mode), sync.then_some(b' '))),
                    "{}", label("", case, false, true, Some(cbs), sync));
                let result = validated(with_conv(conv_flags("", case, true, true, sync), Some(cbs)));
                ::std::assert_eq!(result, Err(ParseError::MultipleBlockUnblock),
                    "{}", label("", case, true, true, Some(cbs), sync));
            }
        }
    }
    ''',
    'block_or_unblock_without_cbs_is_rejected_for_every_conversion': r'''
    let result = validated(with_conv(conv_flags("ascii", "", false, true, false), None));
    let _locale = CLocale::enter();
    ::std::assert_eq!(result, Err(ParseError::BlockUnblockWithoutCBS), "conv=ascii,unblock without cbs");
    for conversion in CONVERSION_NAMES {
        for case in CASE_NAMES {
            for (block, unblock) in [(true, false), (false, true), (true, true)] {
                for sync in [false, true] {
                    let result = validated(with_conv(conv_flags(conversion, case, block, unblock, sync), None));
                    ::std::assert_eq!(result, Err(ParseError::BlockUnblockWithoutCBS),
                        "{}", label(conversion, case, block, unblock, None, sync));
                }
            }
        }
    }
    ''',
    'conflicting_options_are_reported_in_a_fixed_order': r'''
    let everything = || ConvFlags {
        ascii: true, ebcdic: true, ibm: true, ucase: true, lcase: true, block: true, unblock: true, excl: true,
        nocreat: true, ..ConvFlags::default()
    };
    let overflow = |conv: ConvFlags, cbs: Option<usize>| Parser {
        conv, cbs, skip: Num::Bytes(u64::MAX), seek: Num::Bytes(u64::MAX), ..Parser::default()
    };
    let result = validated(overflow(everything(), None));
    let _locale = CLocale::enter();
    ::std::assert_eq!(result, Err(ParseError::MultipleFmtTable), "ascii,ebcdic,ibm,ucase,lcase,block,unblock,excl,nocreat, no cbs, skip and seek too large");
    for (ascii, ebcdic, ibm) in [(true, true, false), (true, false, true), (false, true, true), (true, true, true)] {
        let conv = ConvFlags { ascii, ebcdic, ibm, ..everything() };
        ::std::assert_eq!(validated(overflow(conv, Some(3))), Err(ParseError::MultipleFmtTable),
            "ascii={ascii} ebcdic={ebcdic} ibm={ibm} with ucase,lcase,block,unblock,excl,nocreat, cbs=3, skip and seek too large");
        let conv = ConvFlags { ascii, ebcdic, ibm, ..ConvFlags::default() };
        ::std::assert_eq!(validated(with_conv(conv, None)), Err(ParseError::MultipleFmtTable),
            "ascii={ascii} ebcdic={ebcdic} ibm={ibm} alone");
    }
    for (name, ascii, ebcdic, ibm) in [("none", false, false, false), ("ascii", true, false, false),
                                       ("ebcdic", false, true, false), ("ibm", false, false, true)] {
        let conv = ConvFlags { ascii, ebcdic, ibm, ..everything() };
        ::std::assert_eq!(validated(overflow(conv, None)), Err(ParseError::MultipleUCaseLCase),
            "conversion {name} with ucase,lcase,block,unblock,excl,nocreat, no cbs, skip and seek too large");
        let conv = ConvFlags { ascii, ebcdic, ibm, ucase: false, ..everything() };
        ::std::assert_eq!(validated(overflow(conv, None)), Err(ParseError::MultipleExclNoCreate),
            "conversion {name} with lcase,block,unblock,excl,nocreat, no cbs, skip and seek too large");
        let conv = ConvFlags { ascii, ebcdic, ibm, ucase: false, nocreat: false, ..everything() };
        ::std::assert_eq!(validated(overflow(conv, None)), Err(ParseError::BlockUnblockWithoutCBS),
            "conversion {name} with lcase,block,unblock,excl, no cbs, skip and seek too large");
    }
    let conv = ConvFlags { block: true, unblock: true, excl: true, ..ConvFlags::default() };
    ::std::assert_eq!(validated(overflow(conv, Some(2))), Err(ParseError::MultipleBlockUnblock),
        "block,unblock,excl, cbs=2, skip and seek too large");
    let result = validated(Parser { skip: Num::Bytes(u64::MAX), seek: Num::Bytes(u64::MAX - 1), ..Parser::default() });
    ::std::assert_eq!(result, Err(too_large("18446744073709551615")), "skip and seek both too large");
    ''',
    'skip_and_seek_scale_by_their_own_block_sizes': r'''
    let result = validated(Parser { ibs: Some(3), obs: Some(5), skip: Num::Blocks(7), seek: Num::Blocks(7), ..Parser::default() });
    ::std::assert_eq!(result, Ok(Seen { ibs: 3, obs: 5, skip: 21, seek: 35, ..defaults() }), "ibs=3 obs=5 skip=7 seek=7");
    let cases = [
        ("skip=3 seek=4", Parser { skip: Num::Blocks(3), seek: Num::Blocks(4), ..Parser::default() },
         Seen { skip: 1536, seek: 2048, ..defaults() }),
        ("bs=4 ibs=3 obs=5 skip=7 seek=8",
         Parser { bs: Some(4), ibs: Some(3), obs: Some(5), skip: Num::Blocks(7), seek: Num::Blocks(8), ..Parser::default() },
         Seen { ibs: 4, obs: 4, skip: 28, seek: 32, buffered: false, ..defaults() }),
        ("ibs=3 obs=5 skip=7B seek=9B",
         Parser { ibs: Some(3), obs: Some(5), skip: Num::Bytes(7), seek: Num::Bytes(9), ..Parser::default() },
         Seen { ibs: 3, obs: 5, skip: 7, seek: 9, ..defaults() }),
        ("ibs=3 obs=5 skip=7 seek=7 iflag=skip_bytes",
         Parser { ibs: Some(3), obs: Some(5), skip: Num::Blocks(7), seek: Num::Blocks(7),
                  iflag: IFlags { skip_bytes: true, ..IFlags::default() }, ..Parser::default() },
         Seen { ibs: 3, obs: 5, skip: 7, seek: 35, iflags: IFlags { skip_bytes: true, ..IFlags::default() }, ..defaults() }),
        ("ibs=3 obs=5 skip=7 seek=7 oflag=seek_bytes",
         Parser { ibs: Some(3), obs: Some(5), skip: Num::Blocks(7), seek: Num::Blocks(7),
                  oflag: OFlags { seek_bytes: true, ..OFlags::default() }, ..Parser::default() },
         Seen { ibs: 3, obs: 5, skip: 21, seek: 7, oflags: OFlags { seek_bytes: true, ..OFlags::default() }, ..defaults() }),
        ("skip=0 seek=0 with both byte flags",
         Parser { skip: Num::Blocks(0), seek: Num::Blocks(0), iflag: IFlags { skip_bytes: true, ..IFlags::default() },
                  oflag: OFlags { seek_bytes: true, ..OFlags::default() }, ..Parser::default() },
         Seen { iflags: IFlags { skip_bytes: true, ..IFlags::default() },
                oflags: OFlags { seek_bytes: true, ..OFlags::default() }, ..defaults() }),
        ("obs=1 seek=7 count=7",
         Parser { obs: Some(1), seek: Num::Blocks(7), count: Some(Num::Blocks(7)), ..Parser::default() },
         Seen { obs: 1, seek: 7, count: Some(Num::Blocks(7)), ..defaults() }),
    ];
    for (name, parser, expected) in cases {
        ::std::assert_eq!(validated(parser), Ok(expected), "{name}");
    }
    ''',
    'skip_and_seek_accept_up_to_i64_max_and_report_larger_byte_counts': r'''
    let result = validated(Parser { skip: Num::Bytes(9_223_372_036_854_775_807), ..Parser::default() });
    ::std::assert_eq!(result, Ok(Seen { skip: 9_223_372_036_854_775_807, ..defaults() }), "skip=9223372036854775807B");
    let accepted = [
        ("seek=9223372036854775807B", Parser { seek: Num::Bytes(9_223_372_036_854_775_807), ..Parser::default() },
         Seen { seek: 9_223_372_036_854_775_807, ..defaults() }),
        ("skip=18014398509481983", Parser { skip: Num::Blocks(18_014_398_509_481_983), ..Parser::default() },
         Seen { skip: 9_223_372_036_854_775_296, ..defaults() }),
        ("ibs=1 skip=9223372036854775807", Parser { ibs: Some(1), skip: Num::Blocks(9_223_372_036_854_775_807), ..Parser::default() },
         Seen { ibs: 1, skip: 9_223_372_036_854_775_807, ..defaults() }),
        ("obs=2 seek=4611686018427387903", Parser { obs: Some(2), seek: Num::Blocks(4_611_686_018_427_387_903), ..Parser::default() },
         Seen { obs: 2, seek: 9_223_372_036_854_775_806, ..defaults() }),
        ("bs=9223372036854775806 skip=1 seek=1",
         Parser { bs: Some(9_223_372_036_854_775_806), skip: Num::Blocks(1), seek: Num::Blocks(1), ..Parser::default() },
         Seen { ibs: 9_223_372_036_854_775_806, obs: 9_223_372_036_854_775_806, skip: 9_223_372_036_854_775_806,
                seek: 9_223_372_036_854_775_806, buffered: false, ..defaults() }),
    ];
    for (name, parser, expected) in accepted {
        ::std::assert_eq!(validated(parser), Ok(expected), "{name}");
    }
    let rejected = [
        ("skip=9223372036854775808B", Parser { skip: Num::Bytes(9_223_372_036_854_775_808), ..Parser::default() },
         "9223372036854775808"),
        ("seek=9223372036854775808B", Parser { seek: Num::Bytes(9_223_372_036_854_775_808), ..Parser::default() },
         "9223372036854775808"),
        ("skip=18014398509481984", Parser { skip: Num::Blocks(18_014_398_509_481_984), ..Parser::default() },
         "9223372036854775808"),
        ("seek=18014398509481985", Parser { seek: Num::Blocks(18_014_398_509_481_985), ..Parser::default() },
         "9223372036854776320"),
        ("skip=18446744073709551615 saturates", Parser { skip: Num::Blocks(u64::MAX), ..Parser::default() },
         "18446744073709551615"),
        ("ibs=2 skip=4611686018427387904", Parser { ibs: Some(2), skip: Num::Blocks(4_611_686_018_427_387_904), ..Parser::default() },
         "9223372036854775808"),
        ("bs=9223372036854775806 seek=2", Parser { bs: Some(9_223_372_036_854_775_806), seek: Num::Blocks(2), ..Parser::default() },
         "18446744073709551612"),
        ("bs=9223372036854775806 seek=3 saturates", Parser { bs: Some(9_223_372_036_854_775_806), seek: Num::Blocks(3), ..Parser::default() },
         "18446744073709551615"),
        ("seek=18446744073709551615B", Parser { seek: Num::Bytes(u64::MAX), ..Parser::default() },
         "18446744073709551615"),
        ("skip=9223372036854775808 with skip_bytes",
         Parser { skip: Num::Blocks(9_223_372_036_854_775_808), iflag: IFlags { skip_bytes: true, ..IFlags::default() }, ..Parser::default() },
         "9223372036854775808"),
    ];
    for (name, parser, value) in rejected {
        let result = validated(parser);
        ::std::assert_eq!(result, Err(too_large(value)), "{name}");
        let text = result.err().map(|error| error.to_string());
        ::std::assert_eq!(text, Some(::std::format!("invalid number: '{value}': {TOO_LARGE}")), "{name}: error text");
    }
    ''',
    'count_keeps_its_unit_and_is_never_scaled': r'''
    let result = validated(Parser { ibs: Some(3), count: Some(Num::Blocks(7)), ..Parser::default() });
    ::std::assert_eq!(result, Ok(Seen { ibs: 3, count: Some(Num::Blocks(7)), ..defaults() }), "ibs=3 count=7");
    let count_bytes = || IFlags { count_bytes: true, ..IFlags::default() };
    let cases = [
        ("no count", Parser::default(), defaults()),
        ("no count, iflag=count_bytes", Parser { iflag: count_bytes(), ..Parser::default() },
         Seen { iflags: count_bytes(), ..defaults() }),
        ("bs=4 count=7", Parser { bs: Some(4), count: Some(Num::Blocks(7)), ..Parser::default() },
         Seen { ibs: 4, obs: 4, count: Some(Num::Blocks(7)), buffered: false, ..defaults() }),
        ("count=7B", Parser { count: Some(Num::Bytes(7)), ..Parser::default() },
         Seen { count: Some(Num::Bytes(7)), ..defaults() }),
        ("count=7B iflag=count_bytes", Parser { count: Some(Num::Bytes(7)), iflag: count_bytes(), ..Parser::default() },
         Seen { count: Some(Num::Bytes(7)), iflags: count_bytes(), ..defaults() }),
        ("count=7 iflag=count_bytes", Parser { count: Some(Num::Blocks(7)), iflag: count_bytes(), ..Parser::default() },
         Seen { count: Some(Num::Bytes(7)), iflags: count_bytes(), ..defaults() }),
        ("count=0", Parser { count: Some(Num::Blocks(0)), ..Parser::default() },
         Seen { count: Some(Num::Blocks(0)), ..defaults() }),
        ("count=18446744073709551615", Parser { count: Some(Num::Blocks(u64::MAX)), ..Parser::default() },
         Seen { count: Some(Num::Blocks(u64::MAX)), ..defaults() }),
        ("count=18446744073709551615 iflag=count_bytes",
         Parser { count: Some(Num::Blocks(u64::MAX)), iflag: count_bytes(), ..Parser::default() },
         Seen { count: Some(Num::Bytes(u64::MAX)), iflags: count_bytes(), ..defaults() }),
        ("skip=2 iflag=count_bytes", Parser { skip: Num::Blocks(2), iflag: count_bytes(), ..Parser::default() },
         Seen { skip: 1024, iflags: count_bytes(), ..defaults() }),
        ("count=3 iflag=skip_bytes", Parser { count: Some(Num::Blocks(3)), iflag: IFlags { skip_bytes: true, ..IFlags::default() }, ..Parser::default() },
         Seen { count: Some(Num::Blocks(3)), iflags: IFlags { skip_bytes: true, ..IFlags::default() }, ..defaults() }),
    ];
    for (name, parser, expected) in cases {
        ::std::assert_eq!(validated(parser), Ok(expected), "{name}");
    }
    ''',
    'block_sizes_default_to_512_and_bs_overrides_both': r'''
    let result = validated(Parser { bs: Some(4), ibs: Some(3), obs: Some(5), ..Parser::default() });
    ::std::assert_eq!(result, Ok(Seen { ibs: 4, obs: 4, buffered: false, ..defaults() }), "bs=4 ibs=3 obs=5");
    let cases: [(Option<usize>, Option<usize>, Option<usize>, usize, usize); 9] = [
        (None, None, None, 512, 512),
        (None, Some(3), None, 3, 512),
        (None, None, Some(5), 512, 5),
        (None, Some(3), Some(5), 3, 5),
        (None, Some(9_223_372_036_854_775_806), Some(1), 9_223_372_036_854_775_806, 1),
        (Some(4), None, None, 4, 4),
        (Some(4), Some(3), None, 4, 4),
        (Some(1), None, Some(5), 1, 1),
        (Some(9_223_372_036_854_775_806), Some(3), Some(5), 9_223_372_036_854_775_806, 9_223_372_036_854_775_806),
    ];
    for (bs, ibs, obs, expected_ibs, expected_obs) in cases {
        let result = validated(Parser { bs, ibs, obs, ..Parser::default() });
        ::std::assert_eq!(result, Ok(Seen { ibs: expected_ibs, obs: expected_obs, buffered: bs.is_none(), ..defaults() }),
            "bs={bs:?} ibs={ibs:?} obs={obs:?}");
    }
    ''',
    'buffering_is_off_only_for_bs_without_a_conv_operand': r'''
    let flags = ConvFlags { swab: true, sync: true, noerror: true, sparse: true, notrunc: true, ..ConvFlags::default() };
    let result = validated(Parser { bs: Some(4), conv: flags, is_conv_specified: false, ..Parser::default() });
    let iconv = IConvFlags { mode: None, swab: true, sync: Some(0), noerror: true };
    let oconv = OConvFlags { sparse: true, notrunc: true, ..OConvFlags::default() };
    ::std::assert_eq!(result, Ok(Seen { ibs: 4, obs: 4, iconv, oconv, buffered: false, ..defaults() }),
        "bs=4 with conversion flags but no conv operand");
    let cases = [
        ("no bs, no conv operand", Parser::default(), (512, 512, true)),
        ("no bs, conv operand", Parser { is_conv_specified: true, ..Parser::default() }, (512, 512, true)),
        ("bs=4, no conv operand", Parser { bs: Some(4), ..Parser::default() }, (4, 4, false)),
        ("bs=4, conv operand with no flags", Parser { bs: Some(4), is_conv_specified: true, ..Parser::default() },
         (4, 4, true)),
        ("ibs=4 obs=4, no conv operand", Parser { ibs: Some(4), obs: Some(4), ..Parser::default() }, (4, 4, true)),
        ("bs=1 cbs=1, no conv operand", Parser { bs: Some(1), cbs: Some(1), ..Parser::default() }, (1, 1, false)),
        ("bs=1 cbs=1, conv operand", Parser { bs: Some(1), cbs: Some(1), is_conv_specified: true, ..Parser::default() },
         (1, 1, true)),
    ];
    for (name, parser, expected) in cases {
        let result = validated(parser);
        ::std::assert_eq!(result.map(|seen| (seen.ibs, seen.obs, seen.buffered, seen.iconv)),
            Ok((expected.0, expected.1, expected.2, IConvFlags { mode: None, swab: false, sync: None, noerror: false })),
            "{name}");
    }
    ''',
    'output_and_input_conversion_flags_map_one_to_one': r'''
    let result = validated(with_conv(ConvFlags { nocreat: true, ..ConvFlags::default() }, None));
    ::std::assert_eq!(result, Ok(Seen { oconv: OConvFlags { nocreat: true, ..OConvFlags::default() }, ..defaults() }),
        "conv=nocreat");
    let cases = [
        ("sparse", ConvFlags { sparse: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { sparse: true, ..OConvFlags::default() }, ..defaults() }),
        ("excl", ConvFlags { excl: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { excl: true, ..OConvFlags::default() }, ..defaults() }),
        ("notrunc", ConvFlags { notrunc: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { notrunc: true, ..OConvFlags::default() }, ..defaults() }),
        ("fdatasync", ConvFlags { fdatasync: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { fdatasync: true, ..OConvFlags::default() }, ..defaults() }),
        ("fsync", ConvFlags { fsync: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { fsync: true, ..OConvFlags::default() }, ..defaults() }),
        ("swab", ConvFlags { swab: true, ..ConvFlags::default() },
         Seen { iconv: IConvFlags { mode: None, swab: true, sync: None, noerror: false }, ..defaults() }),
        ("noerror", ConvFlags { noerror: true, ..ConvFlags::default() },
         Seen { iconv: IConvFlags { mode: None, swab: false, sync: None, noerror: true }, ..defaults() }),
        ("sync", ConvFlags { sync: true, ..ConvFlags::default() },
         Seen { iconv: IConvFlags { mode: None, swab: false, sync: Some(0), noerror: false }, ..defaults() }),
        ("sparse,excl,notrunc,fdatasync,fsync,swab,noerror",
         ConvFlags { sparse: true, excl: true, notrunc: true, fdatasync: true, fsync: true, swab: true, noerror: true,
                     ..ConvFlags::default() },
         Seen { oconv: OConvFlags { sparse: true, excl: true, nocreat: false, notrunc: true, fdatasync: true, fsync: true },
                iconv: IConvFlags { mode: None, swab: true, sync: None, noerror: true }, ..defaults() }),
        ("sparse,nocreat,notrunc,fdatasync,fsync",
         ConvFlags { sparse: true, nocreat: true, notrunc: true, fdatasync: true, fsync: true, ..ConvFlags::default() },
         Seen { oconv: OConvFlags { sparse: true, excl: false, nocreat: true, notrunc: true, fdatasync: true, fsync: true },
                ..defaults() }),
    ];
    for (name, conv, expected) in cases {
        ::std::assert_eq!(validated(with_conv(conv, None)), Ok(expected), "conv={name}");
    }
    ''',
    'file_names_status_and_flag_sets_pass_through': r'''
    let every_iflag = || IFlags {
        cio: true, direct: true, directory: true, dsync: true, sync: true, nocache: true, nonblock: true,
        noatime: true, noctty: true, nofollow: true, nolinks: true, binary: true, text: true, fullblock: true,
        count_bytes: true, skip_bytes: true,
    };
    let every_oflag = || OFlags {
        append: true, cio: true, direct: true, directory: true, dsync: true, sync: true, nocache: true,
        nonblock: true, noatime: true, noctty: true, nofollow: true, nolinks: true, binary: true, text: true,
        seek_bytes: true,
    };
    let result = validated(Parser {
        infile: Some(String::new()),
        outfile: Some("ü=x,y".to_string()),
        status: Some(StatusLevel::Noxfer),
        iflag: every_iflag(),
        oflag: every_oflag(),
        ..Parser::default()
    });
    ::std::assert_eq!(result, Ok(Seen {
        infile: Some(String::new()),
        outfile: Some("ü=x,y".to_string()),
        status: Some(StatusLevel::Noxfer),
        iflags: every_iflag(),
        oflags: every_oflag(),
        ..defaults()
    }), "empty infile, outfile \"ü=x,y\", status=noxfer, every input and output flag");
    for status in [None, Some(StatusLevel::None), Some(StatusLevel::Noxfer), Some(StatusLevel::Progress)] {
        let result = validated(Parser { infile: Some("in".to_string()), outfile: None, status, ..Parser::default() });
        ::std::assert_eq!(result, Ok(Seen { infile: Some("in".to_string()), status, ..defaults() }), "status {status:?}");
    }
    let name = "\u{1F600} \t-".repeat(500);
    let result = validated(Parser { infile: None, outfile: Some(name.clone()), ..Parser::default() });
    ::std::assert_eq!(result.map(|seen| (seen.infile, seen.outfile)), Ok((None, Some(name))), "3500-byte outfile");
    ''',
}
