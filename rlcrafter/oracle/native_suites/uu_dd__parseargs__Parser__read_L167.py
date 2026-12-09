"""Supplemental cases for uu_dd::parseargs::Parser::read."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 5068
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::borrow::Cow;
use ::std::cell::Cell;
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

fn failure(operand: &str, error: ParseError) -> Result<Parser, (String, ParseError)> {
    Err((operand.to_string(), error))
}

fn operands_from_clap(arguments: &[&str]) -> ::clap::ArgMatches {
    match crate::uu_app().try_get_matches_from(arguments) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("dd argument parsing of {arguments:?} failed: {error}"),
    }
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
    'no_operands_return_the_parser_unchanged': r'''
    let result = preset().read(::std::iter::empty::<&str>());
    ::std::assert_eq!(result, Ok(preset()), "preset parser, empty iterator");
    ::std::assert_eq!(Parser::default().read(Vec::<String>::new()), Ok(Parser::default()),
        "default parser, empty Vec<String>");
    ::std::assert_eq!(preset().read([""; 0]), Ok(preset()), "preset parser, empty array");
    ''',
    'operands_apply_in_order_and_later_values_win': r'''
    let result = Parser::default().read([
        "bs=1", "bs=2k", "if=a", "if=b", "of=c", "of=", "ibs=3", "ibs=4", "obs=5", "obs=6w", "cbs=7", "cbs=8",
        "skip=9", "iseek=10B", "seek=11B", "oseek=12", "count=13B", "count=14", "status=progress", "status=noxfer",
    ]);
    let expected = Parser {
        infile: Some("b".to_string()),
        outfile: Some(String::new()),
        bs: Some(2048),
        ibs: Some(4),
        obs: Some(12),
        cbs: Some(8),
        skip: Num::Bytes(10),
        seek: Num::Blocks(12),
        count: Some(Num::Blocks(14)),
        status: Some(StatusLevel::Noxfer),
        ..Parser::default()
    };
    ::std::assert_eq!(result, Ok(expected), "parser after twenty operands");
    ''',
    'operands_build_on_the_state_from_before_the_call': r'''
    let result = preset().read(["ibs=3", "conv=sync", "iflag=count_bytes", "oflag=seek_bytes", "of=new-out"]);
    let expected = Parser {
        outfile: Some("new-out".to_string()),
        ibs: Some(3),
        conv: ConvFlags { swab: true, sync: true, ..ConvFlags::default() },
        iflag: IFlags { fullblock: true, count_bytes: true, ..IFlags::default() },
        oflag: OFlags { append: true, seek_bytes: true, ..OFlags::default() },
        ..preset()
    };
    ::std::assert_eq!(result, Ok(expected), "preset parser after five operands");
    ''',
    'flag_operands_accumulate_across_operands': r'''
    let result = Parser::default().read([
        "conv=swab", "conv=sync,noerror", "conv=swab", "iflag=fullblock", "iflag=skip_bytes,nonblock",
        "oflag=append", "oflag=seek_bytes,direct", "iflag=append,seek_bytes", "oflag=fullblock,count_bytes",
    ]);
    let expected = Parser {
        conv: ConvFlags { swab: true, sync: true, noerror: true, ..ConvFlags::default() },
        is_conv_specified: true,
        iflag: IFlags { fullblock: true, skip_bytes: true, nonblock: true, ..IFlags::default() },
        oflag: OFlags { append: true, seek_bytes: true, direct: true, ..OFlags::default() },
        ..Parser::default()
    };
    ::std::assert_eq!(result, Ok(expected), "parser after nine flag operands");
    ''',
    'a_failing_operand_is_returned_whole_with_its_error': r'''
    let result = Parser::default().read(["bs=0"]);
    ::std::assert_eq!(result, failure("bs=0", ParseError::InvalidNumber("0".to_string())), "bs=0");
    let cases = [
        ("", ParseError::UnrecognizedOperand(String::new())),
        ("bs", ParseError::UnrecognizedOperand("bs".to_string())),
        ("BS=1", ParseError::UnrecognizedOperand("BS=1".to_string())),
        ("naïve", ParseError::UnrecognizedOperand("naïve".to_string())),
        ("cbs=", ParseError::InvalidNumber(String::new())),
        ("ibs=9223372036854775807",
         ParseError::InvalidNumberWithErrMsg("9223372036854775807".to_string(), TOO_LARGE.to_string())),
        ("count=abc", ParseError::MultiplierStringParseFailure("abc".to_string())),
        ("count==1", ParseError::InvalidNumber("=1".to_string())),
        ("seek=-1", ParseError::InvalidNumber("-1".to_string())),
        ("conv=ascii,ASCII", ParseError::ConvFlagNoMatch("ASCII".to_string())),
        ("iflag=cio", ParseError::Unimplemented("cio".to_string())),
        ("iflag=bogus", ParseError::FlagNoMatch("bogus".to_string())),
        ("oflag=fullblock,x", ParseError::OutputFlagNoMatch("x".to_string())),
        ("status=Progress", ParseError::StatusLevelNotRecognized("Progress".to_string())),
    ];
    for (operand, error) in cases {
        ::std::assert_eq!(Parser::default().read([operand]), failure(operand, error), "operand {operand:?}");
    }
    ''',
    'reading_stops_at_the_first_failing_operand': r'''
    let pulled = Cell::new(0usize);
    let operands = ["if=a", "bad", "bs=0", "of=b"];
    let result = Parser::default().read(operands.iter().inspect(|_| pulled.set(pulled.get() + 1)));
    ::std::assert_eq!(result, failure("bad", ParseError::UnrecognizedOperand("bad".to_string())),
        "if=a bad bs=0 of=b");
    ::std::assert_eq!(pulled.get(), 2, "operands taken from the iterator for if=a bad bs=0 of=b");
    let pulled = Cell::new(0usize);
    let operands = ["bs=1", "of=x", "count=bad", "bs=0", "status=wrong"];
    let result = Parser::default().read(operands.iter().inspect(|_| pulled.set(pulled.get() + 1)));
    ::std::assert_eq!(result, failure("count=bad", ParseError::MultiplierStringParseFailure("bad".to_string())),
        "bs=1 of=x count=bad bs=0 status=wrong");
    ::std::assert_eq!(pulled.get(), 3, "operands taken from the iterator for bs=1 of=x count=bad bs=0 status=wrong");
    let pulled = Cell::new(0usize);
    let operands = ["bs=1", "of=x", "status=wrong"];
    let result = Parser::default().read(operands.iter().inspect(|_| pulled.set(pulled.get() + 1)));
    ::std::assert_eq!(result, failure("status=wrong", ParseError::StatusLevelNotRecognized("wrong".to_string())),
        "bs=1 of=x status=wrong");
    ::std::assert_eq!(pulled.get(), 3, "operands taken from the iterator for bs=1 of=x status=wrong");
    let pulled = Cell::new(0usize);
    let operands = ["bs=1", "of=x", "status=none"];
    let result = Parser::default().read(operands.iter().inspect(|_| pulled.set(pulled.get() + 1)));
    let expected = Parser { bs: Some(1), outfile: Some("x".to_string()), status: Some(StatusLevel::None), ..Parser::default() };
    ::std::assert_eq!(result, Ok(expected), "bs=1 of=x status=none");
    ::std::assert_eq!(pulled.get(), 3, "operands taken from the iterator for bs=1 of=x status=none");
    ''',
    'owned_borrowed_and_adapted_operands_read_alike': r'''
    let result = Parser::default().read(::std::vec!["bs=4".to_string(), "if=in".to_string(), "conv=ucase".to_string()]);
    let expected = || Parser {
        bs: Some(4),
        infile: Some("in".to_string()),
        conv: ConvFlags { ucase: true, ..ConvFlags::default() },
        is_conv_specified: true,
        ..Parser::default()
    };
    ::std::assert_eq!(result, Ok(expected()), "Vec<String>");
    let owned: Vec<String> = ["bs=4", "if=in", "conv=ucase"].iter().map(|operand| operand.to_string()).collect();
    ::std::assert_eq!(Parser::default().read(&owned), Ok(expected()), "&Vec<String>");
    ::std::assert_eq!(Parser::default().read(owned.iter().map(String::as_str)), Ok(expected()), "iterator of &str");
    let boxed: Vec<Box<str>> = owned.iter().map(|operand| operand.as_str().into()).collect();
    ::std::assert_eq!(Parser::default().read(boxed), Ok(expected()), "Vec<Box<str>>");
    let mixed: Vec<Cow<'_, str>> = ::std::vec![Cow::Borrowed("bs=4"), Cow::Owned("if=in".to_string()), Cow::Borrowed("conv=ucase")];
    ::std::assert_eq!(Parser::default().read(mixed), Ok(expected()), "Vec<Cow<str>>");
    ::std::assert_eq!(Parser::default().read([&owned[0], &owned[1], &owned[2]]), Ok(expected()), "[&String; 3]");
    ::std::assert_eq!(Parser::default().read(Some("of=out")),
        Ok(Parser { outfile: Some("out".to_string()), ..Parser::default() }), "Option<&str>");
    ::std::assert_eq!(Parser::default().read(::std::iter::once("of=out".to_string())),
        Ok(Parser { outfile: Some("out".to_string()), ..Parser::default() }), "iter::once(String)");
    ''',
    'operands_from_clap_read_like_the_utility': r'''
    let direct = Parser::default().read(["if=in", "bs=2x3", "conv=sync", "status=none"]);
    let expected = || Parser {
        infile: Some("in".to_string()),
        bs: Some(6),
        conv: ConvFlags { sync: true, ..ConvFlags::default() },
        is_conv_specified: true,
        status: Some(StatusLevel::None),
        ..Parser::default()
    };
    ::std::assert_eq!(direct, Ok(expected()), "if=in bs=2x3 conv=sync status=none given directly");
    let matches = operands_from_clap(&["dd", "if=in", "bs=2x3", "conv=sync", "status=none"]);
    let result = Parser::default().read(
        matches.get_many::<String>(crate::datastructures::options::OPERANDS).unwrap_or_default());
    ::std::assert_eq!(result, Ok(expected()), "dd if=in bs=2x3 conv=sync status=none");
    let matches = operands_from_clap(&["dd", "of=x", "bs=0", "if=y"]);
    let result = Parser::default().read(
        matches.get_many::<String>(crate::datastructures::options::OPERANDS).unwrap_or_default());
    ::std::assert_eq!(result, failure("bs=0", ParseError::InvalidNumber("0".to_string())), "dd of=x bs=0 if=y");
    let matches = operands_from_clap(&["dd"]);
    let result = preset().read(
        matches.get_many::<String>(crate::datastructures::options::OPERANDS).unwrap_or_default());
    ::std::assert_eq!(result, Ok(preset()), "dd with no operands");
    let matches = operands_from_clap(&["dd", "--", "-x=1"]);
    let result = Parser::default().read(
        matches.get_many::<String>(crate::datastructures::options::OPERANDS).unwrap_or_default());
    ::std::assert_eq!(result, failure("-x=1", ParseError::UnrecognizedOperand("-x=1".to_string())), "dd -- -x=1");
    ''',
    'every_one_of_many_operands_is_read': r'''
    let pulled = Cell::new(0usize);
    let result = Parser::default().read(
        (0..1000).map(|index| ::std::format!("count={index}"))
            .chain(::std::iter::once(::std::format!("if={}", "n".repeat(10_000))))
            .inspect(|_| pulled.set(pulled.get() + 1)));
    let long_name = "n".repeat(10_000);
    let expected = Parser { count: Some(Num::Blocks(999)), infile: Some(long_name.clone()), ..Parser::default() };
    ::std::assert_eq!(result, Ok(expected), "1000 count operands and one if operand");
    ::std::assert_eq!(pulled.get(), 1001, "operands taken from the iterator");
    let mut operands: Vec<String> = (0..1000).map(|index| ::std::format!("count={index}")).collect();
    operands.push(::std::format!("if={long_name}"));
    operands.push("count=x".to_string());
    let result = Parser::default().read(&operands);
    ::std::assert_eq!(result, failure("count=x", ParseError::InvalidNumber("x".to_string())),
        "1001 operands followed by count=x");
    ''',
    'warnings_are_written_only_for_operands_read_before_a_failure': r'''
    let direct = Parser::default().read(["count=0x5", "bad", "seek=0x2"]);
    ::std::assert_eq!(direct, failure("bad", ParseError::UnrecognizedOperand("bad".to_string())), "count=0x5 bad seek=0x2");
    let dir = ::tempfile::tempdir().unwrap();
    let (result, written) = with_stderr_in(dir.path(), "failing",
        || Parser::default().read(["count=0x5", "skip=0x0x1", "bad", "seek=0x2", "bs=0x3"]));
    ::std::assert_eq!(result, failure("bad", ParseError::UnrecognizedOperand("bad".to_string())),
        "count=0x5 skip=0x0x1 bad seek=0x2 bs=0x3");
    ::std::assert_eq!(String::from_utf8_lossy(&written), zero_multiplier_warning().repeat(3),
        "standard error during count=0x5 skip=0x0x1 bad seek=0x2 bs=0x3");
    let (result, written) = with_stderr_in(dir.path(), "succeeding",
        || Parser::default().read(["count=0x5", "of=0x1", "seek=0x2B", "skip=7x0"]));
    let expected = Parser { count: Some(Num::Blocks(0)), outfile: Some("0x1".to_string()), seek: Num::Bytes(0),
                            skip: Num::Blocks(0), ..Parser::default() };
    ::std::assert_eq!(result, Ok(expected), "count=0x5 of=0x1 seek=0x2B skip=7x0");
    ::std::assert_eq!(String::from_utf8_lossy(&written), zero_multiplier_warning().repeat(2),
        "standard error during count=0x5 of=0x1 seek=0x2B skip=7x0");
    let (result, written) = with_stderr_in(dir.path(), "bs-error", || Parser::default().read(["bs=0x3", "count=0x1"]));
    ::std::assert_eq!(result, failure("bs=0x3", ParseError::InvalidNumber("0x3".to_string())), "bs=0x3 count=0x1");
    ::std::assert_eq!(String::from_utf8_lossy(&written), zero_multiplier_warning(), "standard error during bs=0x3 count=0x1");
    ''',
    'failing_operand_text_is_returned_exactly': r'''
    let result = Parser::default().read(["if=ok", " status=none "]);
    ::std::assert_eq!(result, failure(" status=none ", ParseError::UnrecognizedOperand(" status=none ".to_string())),
        "if=ok, then status=none with spaces around it");
    let cases = [
        (["of=out", "conv=sync,ünï"], "conv=sync,ünï", ParseError::ConvFlagNoMatch("ünï".to_string())),
        (["if=a=b", "bs=1 "], "bs=1 ", ParseError::InvalidNumber("1 ".to_string())),
        (["of=x", "skip=="], "skip==", ParseError::InvalidNumber("=".to_string())),
        (["bs=1", "iflag=direct,FULLBLOCK"], "iflag=direct,FULLBLOCK", ParseError::FlagNoMatch("FULLBLOCK".to_string())),
        (["count=1", "obs=1\t"], "obs=1\t", ParseError::InvalidNumber("1\t".to_string())),
        (["ibs=1", "ibs\u{0}=1"], "ibs\u{0}=1", ParseError::UnrecognizedOperand("ibs\u{0}=1".to_string())),
    ];
    for (operands, operand, error) in cases {
        ::std::assert_eq!(Parser::default().read(operands), failure(operand, error), "operands {operands:?}");
    }
    ''',
}
