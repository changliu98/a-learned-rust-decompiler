"""Supplemental cases for uu_dd::parseargs::Parser::parse_operand."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 10563
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::fd::AsRawFd;

const TOO_LARGE: &str = "Value too large for defined data type";

/// A parser with every field away from its default.
fn preset() -> Parser {
    Parser {
        infile: Some("preset-in".to_string()),
        outfile: Some("preset-out".to_string()),
        bs: Some(7),
        ibs: Some(9),
        obs: Some(10),
        cbs: Some(8),
        skip: Num::Bytes(11),
        seek: Num::Blocks(12),
        count: Some(Num::Bytes(13)),
        conv: ConvFlags { swab: true, ..ConvFlags::default() },
        is_conv_specified: true,
        iflag: IFlags { fullblock: true, ..IFlags::default() },
        oflag: OFlags { append: true, ..OFlags::default() },
        status: Some(StatusLevel::Noxfer),
    }
}

fn too_large(value: &str) -> ParseError {
    ParseError::InvalidNumberWithErrMsg(value.to_string(), TOO_LARGE.to_string())
}

fn invalid(value: &str) -> ParseError {
    ParseError::InvalidNumber(value.to_string())
}

fn unparsable(value: &str) -> ParseError {
    ParseError::MultiplierStringParseFailure(value.to_string())
}

fn unrecognized(operand: &str) -> ParseError {
    ParseError::UnrecognizedOperand(operand.to_string())
}

/// Applies one operand to `parser`, then checks the result and the whole parser.
fn expect(parser: &mut Parser, operand: &str, result: Result<(), ParseError>, after: &Parser) {
    ::std::assert_eq!(parser.parse_operand(operand), result, "result of {operand:?}");
    ::std::assert_eq!(&*parser, after, "parser after {operand:?}");
}

/// Applies one operand to a default parser, then checks the result and the whole parser.
fn from_default(operand: &str, result: Result<(), ParseError>, after: Parser) {
    let mut parser = Parser::default();
    expect(&mut parser, operand, result, &after);
}

/// The line the original writes to standard error for each zero factor before an `x`.
fn zero_multiplier_warning() -> String {
    ::std::format!("{}: warning: {}\n", ::uucore::util_name(),
        ::uucore::translate!("dd-warning-zero-multiplier", "zero" => "0x".quote(), "alternative" => "00x".quote()))
}

/// Puts descriptor 2 back when dropped.
struct StderrGuard(i32);

impl Drop for StderrGuard {
    fn drop(&mut self) {
        unsafe {
            ::libc::dup2(self.0, 2);
            ::libc::close(self.0);
        }
    }
}

/// Runs `call` with descriptor 2 on a new file in `dir`, restores descriptor 2, and returns the bytes written to it.
fn with_stderr_in<T>(dir: &::std::path::Path, name: &str, call: impl FnOnce() -> T) -> (T, Vec<u8>) {
    let path = dir.join(name);
    let file = ::std::fs::File::create(&path).unwrap();
    let saved = unsafe { ::libc::dup(2) };
    ::std::assert!(saved >= 0, "dup(2)");
    let guard = StderrGuard(saved);
    ::std::assert_eq!(unsafe { ::libc::dup2(file.as_raw_fd(), 2) }, 2, "dup2 onto descriptor 2");
    let value = call();
    ::std::mem::drop(guard);
    (value, ::std::fs::read(&path).unwrap())
}
'''
CASES = {
    'operands_without_an_equals_sign_are_unrecognized_and_change_nothing': r'''
    let mut parser = preset();
    ::std::assert_eq!(parser.parse_operand("bs"), Err(unrecognized("bs")), "result of bs");
    ::std::assert_eq!(parser, preset(), "preset parser after bs");
    for operand in ["", "if", "of", "conv", "ascii", "status", "-", "--bs", "bs:1", "naïve", "bs\u{0}1", "1024",
                    "count 5", "\u{2260}"] {
        expect(&mut parser, operand, Err(unrecognized(operand)), &preset());
        from_default(operand, Err(unrecognized(operand)), Parser::default());
    }
    ''',
    'unknown_keys_are_unrecognized_with_the_whole_operand': r'''
    let mut parser = preset();
    ::std::assert_eq!(parser.parse_operand("BS=1"), Err(unrecognized("BS=1")), "result of BS=1");
    ::std::assert_eq!(parser, preset(), "preset parser after BS=1");
    for operand in ["Bs=1", " bs=1", "bs =1", "=1", "=", "==", "b=1", "bss=1", "iseek2=1", "conv-=x",
                    "status =none", "-bs=1", "--bs=1", "\u{fc}nknown=1", "input=x", "ifl=x", "flag=x",
                    "skip_bytes=1", "IF=x", "Of=x", "COUNT=1", "seeks=1", "i=x", "bs\u{0}=1", "conv,=ascii"] {
        expect(&mut parser, operand, Err(unrecognized(operand)), &preset());
        from_default(operand, Err(unrecognized(operand)), Parser::default());
    }
    ''',
    'each_block_size_key_sets_only_its_own_field': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("cbs=80"), Ok(()), "result of cbs=80");
    ::std::assert_eq!(parser, Parser { cbs: Some(80), ..Parser::default() }, "parser after cbs=80");
    from_default("bs=1", Ok(()), Parser { bs: Some(1), ..Parser::default() });
    from_default("ibs=2", Ok(()), Parser { ibs: Some(2), ..Parser::default() });
    from_default("obs=3", Ok(()), Parser { obs: Some(3), ..Parser::default() });
    let mut parser = preset();
    expect(&mut parser, "bs=100", Ok(()), &Parser { bs: Some(100), ..preset() });
    expect(&mut parser, "cbs=101", Ok(()), &Parser { bs: Some(100), cbs: Some(101), ..preset() });
    expect(&mut parser, "ibs=102", Ok(()), &Parser { bs: Some(100), cbs: Some(101), ibs: Some(102), ..preset() });
    expect(&mut parser, "obs=103", Ok(()),
        &Parser { bs: Some(100), cbs: Some(101), ibs: Some(102), obs: Some(103), ..preset() });
    expect(&mut parser, "bs=104", Ok(()),
        &Parser { bs: Some(104), cbs: Some(101), ibs: Some(102), obs: Some(103), ..preset() });
    ''',
    'block_size_values_take_suffixes_and_products': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("ibs=1kx2w"), Ok(()), "result of ibs=1kx2w");
    ::std::assert_eq!(parser, Parser { ibs: Some(4096), ..Parser::default() }, "parser after ibs=1kx2w");
    let values: [(&str, usize); 24] = [
        ("1", 1), ("5c", 5), ("3w", 6), ("2b", 1024), ("1K", 1024), ("1k", 1024), ("1kB", 1000), ("1KB", 1000),
        ("1KiB", 1024), ("2M", 2_097_152), ("2MB", 2_000_000), ("2MiB", 2_097_152), ("1G", 1_073_741_824),
        ("1T", 1_099_511_627_776), ("2x3", 6), ("2x3x4", 24), ("4cx2", 8), ("1B", 1), ("01", 1), ("0010", 8),
        ("4294967296", 4_294_967_296), ("1E", 1_152_921_504_606_846_976),
        ("3x3074457345618258602", 9_223_372_036_854_775_806), ("9223372036854775806", 9_223_372_036_854_775_806),
    ];
    for (value, size) in values {
        from_default(&::std::format!("bs={value}"), Ok(()), Parser { bs: Some(size), ..Parser::default() });
        from_default(&::std::format!("cbs={value}"), Ok(()), Parser { cbs: Some(size), ..Parser::default() });
        from_default(&::std::format!("ibs={value}"), Ok(()), Parser { ibs: Some(size), ..Parser::default() });
        from_default(&::std::format!("obs={value}"), Ok(()), Parser { obs: Some(size), ..Parser::default() });
    }
    ''',
    'block_size_errors_name_the_value_and_keep_the_previous_size': r'''
    let mut parser = preset();
    ::std::assert_eq!(parser.parse_operand("bs=0"), Err(invalid("0")), "result of bs=0");
    ::std::assert_eq!(parser, preset(), "preset parser after bs=0");
    let values: [(&str, fn(&str) -> ParseError); 24] = [
        ("0", invalid), ("00", invalid), ("0x9", invalid), ("9x0", invalid), ("0b", invalid), ("", invalid),
        ("-1", invalid), ("+1", invalid), ("1x", invalid), ("x1", invalid), ("1.5", invalid), ("1 ", invalid),
        (" 1", invalid), ("1e3", invalid), ("18446744073709551615x2", invalid),
        ("abc", unparsable), ("2bc", unparsable), ("1wb", unparsable),
        ("9223372036854775807", too_large), ("18446744073709551615", too_large), ("18446744073709551616", too_large),
        ("8E", too_large), ("1Z", too_large), ("4611686018427387904x2", too_large),
    ];
    for (value, error) in values {
        for key in ["bs", "cbs", "ibs", "obs"] {
            let operand = ::std::format!("{key}={value}");
            expect(&mut parser, &operand, Err(error(value)), &preset());
            from_default(&operand, Err(error(value)), Parser::default());
        }
    }
    for value in ["9223372036854775807", "8E", "4611686018427387904x2"] {
        let text = parser.parse_operand(&::std::format!("obs={value}")).map_err(|error| error.to_string());
        ::std::assert_eq!(text, Err(::std::format!("invalid number: '{value}': {TOO_LARGE}")), "error text of obs={value}");
    }
    ::std::assert_eq!(parser, preset(), "preset parser after every rejected size");
    ''',
    'conv_sets_each_named_flag_and_marks_conv_specified': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("conv=noerror"), Ok(()), "result of conv=noerror");
    ::std::assert_eq!(parser, Parser { conv: ConvFlags { noerror: true, ..ConvFlags::default() }, is_conv_specified: true,
        ..Parser::default() }, "parser after conv=noerror");
    let flags: [(&str, ConvFlags); 16] = [
        ("ascii", ConvFlags { ascii: true, ..ConvFlags::default() }),
        ("ebcdic", ConvFlags { ebcdic: true, ..ConvFlags::default() }),
        ("ibm", ConvFlags { ibm: true, ..ConvFlags::default() }),
        ("lcase", ConvFlags { lcase: true, ..ConvFlags::default() }),
        ("ucase", ConvFlags { ucase: true, ..ConvFlags::default() }),
        ("block", ConvFlags { block: true, ..ConvFlags::default() }),
        ("unblock", ConvFlags { unblock: true, ..ConvFlags::default() }),
        ("swab", ConvFlags { swab: true, ..ConvFlags::default() }),
        ("sync", ConvFlags { sync: true, ..ConvFlags::default() }),
        ("noerror", ConvFlags { noerror: true, ..ConvFlags::default() }),
        ("sparse", ConvFlags { sparse: true, ..ConvFlags::default() }),
        ("excl", ConvFlags { excl: true, ..ConvFlags::default() }),
        ("nocreat", ConvFlags { nocreat: true, ..ConvFlags::default() }),
        ("notrunc", ConvFlags { notrunc: true, ..ConvFlags::default() }),
        ("fdatasync", ConvFlags { fdatasync: true, ..ConvFlags::default() }),
        ("fsync", ConvFlags { fsync: true, ..ConvFlags::default() }),
    ];
    for (name, conv) in flags {
        from_default(&::std::format!("conv={name}"), Ok(()), Parser { conv, is_conv_specified: true, ..Parser::default() });
    }
    from_default("conv=ascii,ascii", Ok(()),
        Parser { conv: ConvFlags { ascii: true, ..ConvFlags::default() }, is_conv_specified: true, ..Parser::default() });
    from_default("conv=excl,nocreat,block,unblock", Ok(()),
        Parser { conv: ConvFlags { excl: true, nocreat: true, block: true, unblock: true, ..ConvFlags::default() },
                 is_conv_specified: true, ..Parser::default() });
    let mut parser = preset();
    expect(&mut parser, "conv=fsync", Ok(()),
        &Parser { conv: ConvFlags { swab: true, fsync: true, ..ConvFlags::default() }, ..preset() });
    ''',
    'conv_failure_keeps_the_mark_and_the_flags_before_the_bad_one': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("conv=sync,bad,swab"), Err(ParseError::ConvFlagNoMatch("bad".to_string())),
        "result of conv=sync,bad,swab");
    ::std::assert_eq!(parser, Parser { conv: ConvFlags { sync: true, ..ConvFlags::default() }, is_conv_specified: true,
        ..Parser::default() }, "parser after conv=sync,bad,swab");
    let marked = |conv: ConvFlags| Parser { conv, is_conv_specified: true, ..Parser::default() };
    from_default("conv=", Err(ParseError::ConvFlagNoMatch(String::new())), marked(ConvFlags::default()));
    from_default("conv=bogus", Err(ParseError::ConvFlagNoMatch("bogus".to_string())), marked(ConvFlags::default()));
    from_default("conv=ASCII", Err(ParseError::ConvFlagNoMatch("ASCII".to_string())), marked(ConvFlags::default()));
    from_default("conv= ascii", Err(ParseError::ConvFlagNoMatch(" ascii".to_string())), marked(ConvFlags::default()));
    from_default("conv=,", Err(ParseError::ConvFlagNoMatch(String::new())), marked(ConvFlags::default()));
    from_default("conv=,ascii", Err(ParseError::ConvFlagNoMatch(String::new())), marked(ConvFlags::default()));
    from_default("conv=ascii,", Err(ParseError::ConvFlagNoMatch(String::new())),
        marked(ConvFlags { ascii: true, ..ConvFlags::default() }));
    from_default("conv=notrunc,ebcdic,sync=1", Err(ParseError::ConvFlagNoMatch("sync=1".to_string())),
        marked(ConvFlags { notrunc: true, ebcdic: true, ..ConvFlags::default() }));
    from_default("conv=ucase,lcase,\u{fc}", Err(ParseError::ConvFlagNoMatch("\u{fc}".to_string())),
        marked(ConvFlags { ucase: true, lcase: true, ..ConvFlags::default() }));
    let mut parser = preset();
    expect(&mut parser, "conv=sparse,wrong", Err(ParseError::ConvFlagNoMatch("wrong".to_string())),
        &Parser { conv: ConvFlags { swab: true, sparse: true, ..ConvFlags::default() }, ..preset() });
    ''',
    'conv_flags_accumulate_and_are_never_cleared': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("conv=ascii"), Ok(()), "result of conv=ascii");
    let marked = |conv: ConvFlags| Parser { conv, is_conv_specified: true, ..Parser::default() };
    ::std::assert_eq!(parser, marked(ConvFlags { ascii: true, ..ConvFlags::default() }), "parser after conv=ascii");
    expect(&mut parser, "conv=ebcdic", Ok(()), &marked(ConvFlags { ascii: true, ebcdic: true, ..ConvFlags::default() }));
    expect(&mut parser, "conv=ascii", Ok(()), &marked(ConvFlags { ascii: true, ebcdic: true, ..ConvFlags::default() }));
    expect(&mut parser, "conv=sync,swab", Ok(()),
        &marked(ConvFlags { ascii: true, ebcdic: true, sync: true, swab: true, ..ConvFlags::default() }));
    expect(&mut parser, "conv=bad", Err(ParseError::ConvFlagNoMatch("bad".to_string())),
        &marked(ConvFlags { ascii: true, ebcdic: true, sync: true, swab: true, ..ConvFlags::default() }));
    expect(&mut parser, "if=x", Ok(()), &Parser { infile: Some("x".to_string()),
        ..marked(ConvFlags { ascii: true, ebcdic: true, sync: true, swab: true, ..ConvFlags::default() }) });
    ''',
    'count_records_blocks_or_bytes_and_keeps_the_previous_count_on_error': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("count=0"), Ok(()), "result of count=0");
    ::std::assert_eq!(parser, Parser { count: Some(Num::Blocks(0)), ..Parser::default() }, "parser after count=0");
    let accepted = [
        ("0B", Num::Bytes(0)), ("5", Num::Blocks(5)), ("5B", Num::Bytes(5)), ("1KiB", Num::Bytes(1024)),
        ("1kB", Num::Bytes(1000)), ("1K", Num::Blocks(1024)), ("2b", Num::Blocks(1024)), ("3w", Num::Blocks(6)),
        ("4c", Num::Blocks(4)), ("1Bx3", Num::Bytes(3)), ("2x3B", Num::Bytes(6)), ("1b2B", Num::Bytes(512)),
        ("1x0", Num::Blocks(0)), ("0x1", Num::Blocks(0)), ("1EB", Num::Bytes(1_000_000_000_000_000_000)),
        ("9223372036854775808", Num::Blocks(9_223_372_036_854_775_808)),
        ("18446744073709551615", Num::Blocks(u64::MAX)),
    ];
    for (value, count) in accepted {
        from_default(&::std::format!("count={value}"), Ok(()), Parser { count: Some(count), ..Parser::default() });
    }
    let rejected: [(&str, fn(&str) -> ParseError); 9] = [
        ("", invalid), ("B", invalid), ("1BB", invalid), ("-1", invalid), ("=1", invalid), ("abc", unparsable),
        ("18446744073709551615x2", invalid), ("18446744073709551616", too_large), ("16E", too_large),
    ];
    let mut parser = preset();
    for (value, error) in rejected {
        let operand = ::std::format!("count={value}");
        expect(&mut parser, &operand, Err(error(value)), &preset());
        from_default(&operand, Err(error(value)), Parser::default());
    }
    ''',
    'skip_seek_and_their_aliases_share_two_fields': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("skip=4"), Ok(()), "result of skip=4");
    ::std::assert_eq!(parser, Parser { skip: Num::Blocks(4), ..Parser::default() }, "parser after skip=4");
    expect(&mut parser, "iseek=5B", Ok(()), &Parser { skip: Num::Bytes(5), ..Parser::default() });
    expect(&mut parser, "seek=2", Ok(()), &Parser { skip: Num::Bytes(5), seek: Num::Blocks(2), ..Parser::default() });
    expect(&mut parser, "oseek=3B", Ok(()), &Parser { skip: Num::Bytes(5), seek: Num::Bytes(3), ..Parser::default() });
    expect(&mut parser, "skip=0", Ok(()), &Parser { skip: Num::Blocks(0), seek: Num::Bytes(3), ..Parser::default() });
    expect(&mut parser, "oseek=1b", Ok(()), &Parser { seek: Num::Blocks(512), ..Parser::default() });
    expect(&mut parser, "iseek=18446744073709551615", Ok(()),
        &Parser { skip: Num::Blocks(u64::MAX), seek: Num::Blocks(512), ..Parser::default() });
    expect(&mut parser, "seek=1x2x3", Ok(()),
        &Parser { skip: Num::Blocks(u64::MAX), seek: Num::Blocks(6), ..Parser::default() });
    expect(&mut parser, "skip=0B", Ok(()), &Parser { skip: Num::Bytes(0), seek: Num::Blocks(6), ..Parser::default() });
    let rejected = [
        ("seek=", invalid("")),
        ("oseek=", invalid("")),
        ("skip=bad", unparsable("bad")),
        ("iseek=", invalid("")),
        ("oseek=-1", invalid("-1")),
        ("skip==", invalid("=")),
        ("seek=18446744073709551616", too_large("18446744073709551616")),
        ("iseek=18446744073709551615x2", invalid("18446744073709551615x2")),
    ];
    for (operand, error) in rejected {
        expect(&mut parser, operand, Err(error),
            &Parser { skip: Num::Bytes(0), seek: Num::Blocks(6), ..Parser::default() });
    }
    ''',
    'file_names_keep_everything_after_the_first_equals_sign': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("if=x=y=z"), Ok(()), "result of if=x=y=z");
    ::std::assert_eq!(parser, Parser { infile: Some("x=y=z".to_string()), ..Parser::default() }, "parser after if=x=y=z");
    let names = ["", "=", " spaced name ", "\u{fc}n\u{ef}\u{a9}\u{f8}d\u{e9}", "a,b", "-", "/dev/stdin", "of=x",
                 "\t", "conv=sync"];
    for name in names {
        from_default(&::std::format!("if={name}"), Ok(()), Parser { infile: Some(name.to_string()), ..Parser::default() });
        from_default(&::std::format!("of={name}"), Ok(()), Parser { outfile: Some(name.to_string()), ..Parser::default() });
    }
    let long_name = "\u{1F600}/".repeat(2000);
    from_default(&::std::format!("of={long_name}"), Ok(()), Parser { outfile: Some(long_name.clone()), ..Parser::default() });
    let mut parser = preset();
    expect(&mut parser, "if=first", Ok(()), &Parser { infile: Some("first".to_string()), ..preset() });
    expect(&mut parser, "if=second", Ok(()), &Parser { infile: Some("second".to_string()), ..preset() });
    expect(&mut parser, "of=", Ok(()), &Parser { infile: Some("second".to_string()), outfile: Some(String::new()), ..preset() });
    ''',
    'iflag_and_oflag_set_flags_ignore_the_other_direction_and_keep_partial_updates': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("iflag=nonblock,bogus,fullblock"), Err(ParseError::FlagNoMatch("bogus".to_string())),
        "result of iflag=nonblock,bogus,fullblock");
    ::std::assert_eq!(parser, Parser { iflag: IFlags { nonblock: true, ..IFlags::default() }, ..Parser::default() },
        "parser after iflag=nonblock,bogus,fullblock");
    let input = |iflag: IFlags| Parser { iflag, ..Parser::default() };
    let output = |oflag: OFlags| Parser { oflag, ..Parser::default() };
    from_default("iflag=append,seek_bytes", Ok(()), Parser::default());
    from_default("oflag=fullblock,count_bytes,skip_bytes", Ok(()), Parser::default());
    from_default("iflag=direct,cio,fullblock", Err(ParseError::Unimplemented("cio".to_string())),
        input(IFlags { direct: true, ..IFlags::default() }));
    from_default("iflag=fullblock,", Err(ParseError::FlagNoMatch(String::new())),
        input(IFlags { fullblock: true, ..IFlags::default() }));
    from_default("iflag=", Err(ParseError::FlagNoMatch(String::new())), Parser::default());
    from_default("iflag=FULLBLOCK", Err(ParseError::FlagNoMatch("FULLBLOCK".to_string())), Parser::default());
    from_default("iflag=nolinks", Err(ParseError::Unimplemented("nolinks".to_string())), Parser::default());
    from_default("iflag=count_bytes,skip_bytes,append", Ok(()),
        input(IFlags { count_bytes: true, skip_bytes: true, ..IFlags::default() }));
    from_default("oflag=sync,bogus", Err(ParseError::OutputFlagNoMatch("bogus".to_string())),
        output(OFlags { sync: true, ..OFlags::default() }));
    from_default("oflag=,append", Err(ParseError::OutputFlagNoMatch(String::new())), Parser::default());
    from_default("oflag=", Err(ParseError::OutputFlagNoMatch(String::new())), Parser::default());
    from_default("oflag=binary", Err(ParseError::Unimplemented("binary".to_string())), Parser::default());
    from_default("oflag=noatime,text", Err(ParseError::Unimplemented("text".to_string())),
        output(OFlags { noatime: true, ..OFlags::default() }));
    from_default("oflag=seek_bytes,nocache,skip_bytes", Ok(()),
        output(OFlags { seek_bytes: true, nocache: true, ..OFlags::default() }));
    let mut parser = preset();
    expect(&mut parser, "iflag=skip_bytes", Ok(()),
        &Parser { iflag: IFlags { fullblock: true, skip_bytes: true, ..IFlags::default() }, ..preset() });
    expect(&mut parser, "oflag=dsync", Ok(()), &Parser {
        iflag: IFlags { fullblock: true, skip_bytes: true, ..IFlags::default() },
        oflag: OFlags { append: true, dsync: true, ..OFlags::default() },
        ..preset()
    });
    ''',
    'zero_factors_before_an_x_each_write_one_warning_line': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("count=0x5"), Ok(()), "result of count=0x5");
    ::std::assert_eq!(parser, Parser { count: Some(Num::Blocks(0)), ..Parser::default() }, "parser after count=0x5");
    let dir = ::tempfile::tempdir().unwrap();
    let cases = [
        ("count=0x5", Ok(()), Parser { count: Some(Num::Blocks(0)), ..Parser::default() }, 1),
        ("skip=0x0x1", Ok(()), Parser { skip: Num::Blocks(0), ..Parser::default() }, 2),
        ("oseek=0x2B", Ok(()), Parser { seek: Num::Bytes(0), ..Parser::default() }, 1),
        ("bs=0x9", Err(invalid("0x9")), Parser::default(), 1),
        ("cbs=0x0", Err(invalid("0x0")), Parser::default(), 1),
        ("ibs=9x0", Err(invalid("9x0")), Parser::default(), 0),
        ("obs=00x5", Err(invalid("00x5")), Parser::default(), 0),
        ("count=5x0x3", Ok(()), Parser { count: Some(Num::Blocks(0)), ..Parser::default() }, 1),
        ("count=0", Ok(()), Parser { count: Some(Num::Blocks(0)), ..Parser::default() }, 0),
        ("if=0x5", Ok(()), Parser { infile: Some("0x5".to_string()), ..Parser::default() }, 0),
        ("conv=0x5", Err(ParseError::ConvFlagNoMatch("0x5".to_string())), Parser { is_conv_specified: true, ..Parser::default() }, 0),
        ("0x5", Err(unrecognized("0x5")), Parser::default(), 0),
    ];
    for (index, (operand, result, after, warnings)) in cases.into_iter().enumerate() {
        let mut parser = Parser::default();
        let (outcome, written) = with_stderr_in(dir.path(), &::std::format!("stderr-{index}"), || parser.parse_operand(operand));
        ::std::assert_eq!(outcome, result, "result of {operand:?}");
        ::std::assert_eq!(parser, after, "parser after {operand:?}");
        ::std::assert_eq!(String::from_utf8_lossy(&written), zero_multiplier_warning().repeat(warnings),
            "standard error during {operand:?}");
    }
    ''',
    'status_sets_each_level_and_keeps_the_previous_one_on_error': r'''
    let mut parser = Parser::default();
    ::std::assert_eq!(parser.parse_operand("status=noxfer"), Ok(()), "result of status=noxfer");
    ::std::assert_eq!(parser, Parser { status: Some(StatusLevel::Noxfer), ..Parser::default() }, "parser after status=noxfer");
    expect(&mut parser, "status=progress", Ok(()), &Parser { status: Some(StatusLevel::Progress), ..Parser::default() });
    expect(&mut parser, "status=none", Ok(()), &Parser { status: Some(StatusLevel::None), ..Parser::default() });
    for value in ["None", "", "progress,none", " none", "NONE", "nonee", "noxfer ", "=none"] {
        expect(&mut parser, &::std::format!("status={value}"), Err(ParseError::StatusLevelNotRecognized(value.to_string())),
            &Parser { status: Some(StatusLevel::None), ..Parser::default() });
        from_default(&::std::format!("status={value}"), Err(ParseError::StatusLevelNotRecognized(value.to_string())),
            Parser::default());
    }
    ''',
}
