"""Supplemental cases for uu_dd::parseargs::Parser::new."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 4052
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const DEFAULT_DEBUG: &str = "Parser { infile: None, outfile: None, bs: None, ibs: None, obs: None, cbs: None, \
skip: Blocks(0), seek: Blocks(0), count: None, conv: ConvFlags { ascii: false, ebcdic: false, ibm: false, \
ucase: false, lcase: false, block: false, unblock: false, swab: false, sync: false, noerror: false, \
sparse: false, excl: false, nocreat: false, notrunc: false, fdatasync: false, fsync: false }, \
is_conv_specified: false, iflag: IFlags { cio: false, direct: false, directory: false, dsync: false, \
sync: false, nocache: false, nonblock: false, noatime: false, noctty: false, nofollow: false, nolinks: false, \
binary: false, text: false, fullblock: false, count_bytes: false, skip_bytes: false }, oflag: OFlags { \
append: false, cio: false, direct: false, directory: false, dsync: false, sync: false, nocache: false, \
nonblock: false, noatime: false, noctty: false, nofollow: false, nolinks: false, binary: false, text: false, \
seek_bytes: false }, status: None }";

/// Every field of a parser, spelled out so that no derived comparison stands in for it.
fn assert_unset(parser: &Parser, label: &str) {
    ::std::assert_eq!(parser.infile, None, "{label}: infile");
    ::std::assert_eq!(parser.outfile, None, "{label}: outfile");
    ::std::assert_eq!(parser.bs, None, "{label}: bs");
    ::std::assert_eq!(parser.ibs, None, "{label}: ibs");
    ::std::assert_eq!(parser.obs, None, "{label}: obs");
    ::std::assert_eq!(parser.cbs, None, "{label}: cbs");
    ::std::assert_eq!(parser.skip, Num::Blocks(0), "{label}: skip");
    ::std::assert_eq!(parser.seek, Num::Blocks(0), "{label}: seek");
    ::std::assert_eq!(parser.count, None, "{label}: count");
    ::std::assert_eq!(parser.conv, ConvFlags::default(), "{label}: conv");
    ::std::assert!(!parser.is_conv_specified, "{label}: is_conv_specified");
    ::std::assert_eq!(parser.iflag, IFlags::default(), "{label}: iflag");
    ::std::assert_eq!(parser.oflag, OFlags::default(), "{label}: oflag");
    ::std::assert_eq!(parser.status, None, "{label}: status");
}
'''
CASES = {
    'new_equals_the_derived_default': r'''
    let parser = Parser::new();
    ::std::assert_eq!(parser, Parser::default(), "Parser::new() against Parser::default()");
    ::std::assert_eq!(::std::format!("{parser:?}"), ::std::format!("{:?}", Parser::default()), "Debug text against Parser::default()");
    ''',
    'new_leaves_file_names_and_block_sizes_unset': r'''
    let parser = Parser::new();
    ::std::assert_eq!(parser.infile, None, "infile");
    ::std::assert_eq!(parser.outfile, None, "outfile");
    ::std::assert_eq!(parser.bs, None, "bs");
    ::std::assert_eq!(parser.ibs, None, "ibs");
    ::std::assert_eq!(parser.obs, None, "obs");
    ::std::assert_eq!(parser.cbs, None, "cbs");
    ''',
    'new_starts_skip_and_seek_at_zero_blocks_with_no_count': r'''
    let parser = Parser::new();
    ::std::assert_eq!(parser.skip, Num::Blocks(0), "skip");
    ::std::assert_eq!(parser.seek, Num::Blocks(0), "seek");
    ::std::assert_eq!(parser.count, None, "count");
    ::std::assert_eq!(parser.skip.to_bytes(4096), 0, "skip in bytes for 4096-byte blocks");
    ::std::assert_eq!(parser.seek.to_bytes(1), 0, "seek in bytes for 1-byte blocks");
    ''',
    'new_clears_every_conversion_flag': r'''
    let parser = Parser::new();
    let ConvFlags {
        ascii, ebcdic, ibm, ucase, lcase, block, unblock, swab, sync, noerror, sparse, excl, nocreat, notrunc,
        fdatasync, fsync,
    } = parser.conv;
    let flags = [
        ("ascii", ascii), ("ebcdic", ebcdic), ("ibm", ibm), ("ucase", ucase), ("lcase", lcase), ("block", block),
        ("unblock", unblock), ("swab", swab), ("sync", sync), ("noerror", noerror), ("sparse", sparse),
        ("excl", excl), ("nocreat", nocreat), ("notrunc", notrunc), ("fdatasync", fdatasync), ("fsync", fsync),
    ];
    let set: Vec<&str> = flags.iter().filter(|(_, value)| *value).map(|(name, _)| *name).collect();
    ::std::assert_eq!(set, Vec::<&str>::new(), "conversion flags set");
    ::std::assert!(!parser.is_conv_specified, "is_conv_specified");
    ''',
    'new_clears_every_input_flag': r'''
    let parser = Parser::new();
    let IFlags {
        cio, direct, directory, dsync, sync, nocache, nonblock, noatime, noctty, nofollow, nolinks, binary, text,
        fullblock, count_bytes, skip_bytes,
    } = parser.iflag;
    let flags = [
        ("cio", cio), ("direct", direct), ("directory", directory), ("dsync", dsync), ("sync", sync),
        ("nocache", nocache), ("nonblock", nonblock), ("noatime", noatime), ("noctty", noctty),
        ("nofollow", nofollow), ("nolinks", nolinks), ("binary", binary), ("text", text),
        ("fullblock", fullblock), ("count_bytes", count_bytes), ("skip_bytes", skip_bytes),
    ];
    let set: Vec<&str> = flags.iter().filter(|(_, value)| *value).map(|(name, _)| *name).collect();
    ::std::assert_eq!(set, Vec::<&str>::new(), "input flags set");
    ''',
    'new_clears_every_output_flag_and_the_status_level': r'''
    let parser = Parser::new();
    let OFlags {
        append, cio, direct, directory, dsync, sync, nocache, nonblock, noatime, noctty, nofollow, nolinks, binary,
        text, seek_bytes,
    } = parser.oflag;
    let flags = [
        ("append", append), ("cio", cio), ("direct", direct), ("directory", directory), ("dsync", dsync),
        ("sync", sync), ("nocache", nocache), ("nonblock", nonblock), ("noatime", noatime), ("noctty", noctty),
        ("nofollow", nofollow), ("nolinks", nolinks), ("binary", binary), ("text", text),
        ("seek_bytes", seek_bytes),
    ];
    let set: Vec<&str> = flags.iter().filter(|(_, value)| *value).map(|(name, _)| *name).collect();
    ::std::assert_eq!(set, Vec::<&str>::new(), "output flags set");
    ::std::assert_eq!(parser.status, None, "status");
    ''',
    'new_debug_text_lists_every_field_unset': r'''
    let parser = Parser::new();
    ::std::assert_eq!(::std::format!("{parser:?}"), DEFAULT_DEBUG, "Debug text of Parser::new()");
    ''',
    'new_parser_validates_to_the_default_settings': r'''
    let result = Parser::new().validate();
    let settings = match result {
        Ok(settings) => settings,
        Err(error) => ::std::panic!("Parser::new().validate() returned Err({error:?})"),
    };
    let Settings { infile, outfile, ibs, obs, skip, seek, count, iconv, iflags, oconv, oflags, status, buffered } =
        settings;
    ::std::assert_eq!((infile, outfile, status), (None, None, None), "infile, outfile, status");
    ::std::assert_eq!((ibs, obs, skip, seek, count, buffered), (512, 512, 0, 0, None, true),
        "ibs, obs, skip, seek, count, buffered");
    ::std::assert_eq!(iconv, IConvFlags { mode: None, swab: false, sync: None, noerror: false }, "iconv");
    ::std::assert_eq!(oconv, OConvFlags::default(), "oconv");
    ::std::assert_eq!(iflags, IFlags::default(), "iflags");
    ::std::assert_eq!(oflags, OFlags::default(), "oflags");
    ''',
    'new_returns_a_fresh_parser_on_every_call': r'''
    let mut first = Parser::new();
    let second = Parser::new();
    assert_unset(&first, "first parser");
    assert_unset(&second, "second parser");
    for operand in ["bs=4", "cbs=2", "count=3B", "skip=5", "seek=6", "if=in", "of=out", "conv=ascii,sync",
                    "iflag=fullblock", "oflag=append", "status=progress"] {
        ::std::assert_eq!(first.parse_operand(operand), Ok(()), "{operand} on the first parser");
    }
    ::std::assert_ne!(first, Parser::default(), "first parser after its operands");
    assert_unset(&second, "second parser after operands on the first");
    let third = Parser::new();
    assert_unset(&third, "parser made after operands on the first");
    ::std::assert_eq!(third, second, "third parser against the second");
    ''',
}
