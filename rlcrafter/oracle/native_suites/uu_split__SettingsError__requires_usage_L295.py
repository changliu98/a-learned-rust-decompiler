"""Supplemental cases for uu_split::SettingsError::requires_usage."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 10836
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::strategy::NumberTypeError;
use ::std::os::unix::ffi::OsStrExt;
use ::uucore::diagnostics::OptionValue;
use ::uucore::parser::parse_size::ParseSizeError;

/// Each error's answer and Debug text, in order.
fn answers(errors: &[SettingsError]) -> Vec<(bool, String)> {
    errors.iter().map(|error| (error.requires_usage(), ::std::format!("{error:?}"))).collect()
}

/// Every error must answer `expected`.
fn expect_answer(errors: &[SettingsError], expected: bool, label: &str) {
    let found = answers(errors);
    let wrong: Vec<&(bool, String)> = found.iter().filter(|(answer, _)| *answer != expected).collect();
    ::std::assert!(wrong.is_empty(), "{label}: expected {expected} for all {} errors; differing: {wrong:?}", found.len());
}

/// Every ParseSizeError variant, with payloads as the size and strategy parsers produce them.
fn size_errors() -> Vec<ParseSizeError> {
    ::std::vec![
        ParseSizeError::InvalidSuffix("'1x'".to_string()),
        ParseSizeError::ParseFailure("0".to_string()),
        ParseSizeError::ParseFailure("'abc'".to_string()),
        ParseSizeError::ParseFailure(String::new()),
        ParseSizeError::SizeTooBig("'1Q'".to_string()),
        ParseSizeError::PhysicalMem("'10%'".to_string()),
    ]
}

/// The error Settings::from gives for `arguments` and `obs_lines`.
fn parse_error(arguments: &[&str], obs_lines: Option<&str>) -> SettingsError {
    let matches = match uu_app().try_get_matches_from(arguments.iter().copied()) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("uu_app rejected {arguments:?}: {error}"),
    };
    match Settings::from(&matches, obs_lines) {
        Ok(_) => ::std::panic!("{arguments:?} with obs_lines {obs_lines:?}: Settings::from returned Ok"),
        Err(error) => error,
    }
}
'''
CASES = {
    'separator_suffix_errors_need_usage_for_any_payload': r'''
    let payloads = [
        OsString::new(),
        OsString::from("/"),
        OsString::from("/abs/path/"),
        OsString::from("dir/"),
        OsString::from("no separator"),
        OsStr::from_bytes(b"\xff/\xfe").to_os_string(),
        OsString::from("\u{0}"),
        OsString::from(::std::format!("{}/", "x".repeat(10_000))),
    ];
    let errors: Vec<SettingsError> = payloads.iter()
        .map(|payload| SettingsError::Suffix(SuffixError::ContainsSeparator(payload.clone())))
        .collect();
    expect_answer(&errors, true, "Suffix(ContainsSeparator(..))");
    ''',
    'other_suffix_errors_need_no_usage': r'''
    let mut errors: Vec<SettingsError> = ["", "x", "-1", "4097", "a/b", "99999999999999999999"].iter()
        .map(|text| SettingsError::Suffix(SuffixError::NotParsable(text.to_string())))
        .collect();
    errors.extend([0, 1, 3, 4096, usize::MAX].into_iter()
        .map(|length| SettingsError::Suffix(SuffixError::TooSmall(length))));
    expect_answer(&errors, false, "Suffix(NotParsable(..)) and Suffix(TooSmall(..))");
    ''',
    'line_count_errors_need_no_usage': r'''
    let mut errors = Vec::new();
    for error in size_errors() {
        errors.push(SettingsError::Strategy(StrategyError::Lines(error, None)));
    }
    for (error, value) in size_errors().into_iter().zip(["1x", "0", "abc", "", "1Q", "10%"]) {
        errors.push(SettingsError::Strategy(StrategyError::Lines(error, Some(OptionValue::new(value, 'l', "lines")))));
    }
    expect_answer(&errors, false, "Strategy(Lines(..))");
    ''',
    'byte_count_errors_need_no_usage': r'''
    let mut errors = Vec::new();
    for error in size_errors() {
        errors.push(SettingsError::Strategy(StrategyError::Bytes(error, None)));
    }
    for (error, value) in size_errors().into_iter().zip(["1x", "0", "abc", "", "1Q", "10%"]) {
        errors.push(SettingsError::Strategy(StrategyError::Bytes(error, Some(OptionValue::new(value, 'b', "bytes")))));
    }
    for (error, value) in size_errors().into_iter().zip(["1x", "0", "abc", "", "1Q", "10%"]) {
        errors.push(SettingsError::Strategy(StrategyError::Bytes(error,
            Some(OptionValue::new(value, 'C', "line-bytes")))));
    }
    expect_answer(&errors, false, "Strategy(Bytes(..))");
    ''',
    'chunk_errors_need_no_usage': r'''
    let mut errors: Vec<SettingsError> = ["", "x", "l/0", "r/0", "l/2/1/x", "99999999999999999999"].iter()
        .map(|text| SettingsError::Strategy(StrategyError::NumberType(NumberTypeError::NumberOfChunks(text.to_string()))))
        .collect();
    errors.extend(["0", "6", "", "abc"].iter()
        .map(|text| SettingsError::Strategy(StrategyError::NumberType(NumberTypeError::ChunkNumber(text.to_string())))));
    expect_answer(&errors, false, "Strategy(NumberType(..))");
    ''',
    'separator_and_block_size_errors_need_no_usage': r'''
    let mut errors: Vec<SettingsError> = ["", "\\n", "\u{e9}", "::", "/", "\u{0}\u{0}"].iter()
        .map(|text| SettingsError::MultiCharacterSeparator(text.to_string()))
        .collect();
    errors.extend(["", "0", "1G", "536870913", "a/b", "-1"].iter()
        .map(|text| SettingsError::InvalidIOBlockSize(text.to_string())));
    expect_answer(&errors, false, "MultiCharacterSeparator(..) and InvalidIOBlockSize(..)");
    ''',
    'errors_from_parsed_arguments': r'''
    let unit_answers = (
        SettingsError::MultipleSeparatorCharacters.requires_usage(),
        SettingsError::FilterWithKthChunkNumber.requires_usage(),
    );
    ::std::assert_eq!(unit_answers, (false, false), "MultipleSeparatorCharacters, FilterWithKthChunkNumber");
    let rows: &[(&[&str], Option<&str>, &str, bool)] = &[
        (&["split", "-l", "2", "-b", "3"], None, "Strategy(MultipleWays)", true),
        (&["split", "-n", "2", "-C", "5"], None, "Strategy(MultipleWays)", true),
        (&["split", "-b", "3"], Some("5"), "Strategy(MultipleWays)", true),
        (&["split", "--additional-suffix=a/b"], None, "Suffix(ContainsSeparator(\"a/b\"))", true),
        (&["split", "--additional-suffix", "/"], None, "Suffix(ContainsSeparator(\"/\"))", true),
        (&["split", "-a", "1", "-n", "100"], None, "Suffix(TooSmall(2))", false),
        (&["split", "-a", "x"], None, "Suffix(NotParsable(\"x\"))", false),
        (&["split", "-t", "ab"], None, "MultiCharacterSeparator(\"ab\")", false),
        (&["split", "-t", "a", "-t", "b"], None, "MultipleSeparatorCharacters", false),
        (&["split", "--io-blksize=0"], None, "InvalidIOBlockSize(\"0\")", false),
        (&["split", "--filter=cat", "-n", "1/2"], None, "FilterWithKthChunkNumber", false),
        (&["split", "-l", "0"], None,
         "Strategy(Lines(ParseFailure(\"0\"), Some(OptionValue { value: \"0\", short: Some('l'), long: Some(\"lines\") })))",
         false),
        (&["split", "-b", "x"], None,
         "Strategy(Bytes(ParseFailure(\"'x'\"), Some(OptionValue { value: \"x\", short: Some('b'), long: Some(\"bytes\") })))",
         false),
        (&["split", "-n", "0"], None, "Strategy(NumberType(NumberOfChunks(\"0\")))", false),
        (&["split"], Some("0"), "Strategy(Lines(ParseFailure(\"0\"), None))", false),
    ];
    for (arguments, obs_lines, debug, expected) in rows {
        let error = parse_error(arguments, *obs_lines);
        let answer = error.requires_usage();
        ::std::assert_eq!((answer, ::std::format!("{error:?}")), (*expected, debug.to_string()),
            "{arguments:?} with obs_lines {obs_lines:?}: (requires_usage, error)");
    }
    ''',
    'answers_follow_the_variant_not_the_message_text': r'''
    let errors = [
        SettingsError::Suffix(SuffixError::ContainsSeparator(OsString::from("plain"))),
        SettingsError::Strategy(StrategyError::MultipleWays),
        SettingsError::Suffix(SuffixError::NotParsable("a/b".to_string())),
        SettingsError::MultiCharacterSeparator("/".to_string()),
        SettingsError::InvalidIOBlockSize("a/b".to_string()),
        SettingsError::Strategy(StrategyError::NumberType(NumberTypeError::NumberOfChunks("a/b".to_string()))),
        SettingsError::Strategy(StrategyError::Lines(ParseSizeError::ParseFailure("a/b".to_string()), None)),
        SettingsError::Strategy(StrategyError::Bytes(
            ParseSizeError::InvalidSuffix("'cannot split in more than one way'".to_string()), None)),
    ];
    let first: Vec<bool> = errors.iter().map(SettingsError::requires_usage).collect();
    let second: Vec<bool> = errors.iter().map(SettingsError::requires_usage).collect();
    let expected = [true, true, false, false, false, false, false, false];
    ::std::assert_eq!((first, second), (expected.to_vec(), expected.to_vec()), "two rounds of answers for {errors:?}");
    ''',
}
