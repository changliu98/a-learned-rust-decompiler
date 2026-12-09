"""Supplemental cases for uu_split::Settings::from."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 11277
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::unix::ffi::OsStrExt;

/// The clap matches of `arguments`, program name included.
fn matches_of(arguments: &[&OsStr]) -> ArgMatches {
    match uu_app().try_get_matches_from(arguments.iter().copied()) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("uu_app rejected {arguments:?}: {error}"),
    }
}

fn parse(arguments: &[&str], obs_lines: Option<&str>) -> Result<Settings, SettingsError> {
    let arguments: Vec<&OsStr> = arguments.iter().map(|argument| OsStr::new(*argument)).collect();
    Settings::from(&matches_of(&arguments), obs_lines)
}

fn accepted(arguments: &[&str], obs_lines: Option<&str>) -> Settings {
    match parse(arguments, obs_lines) {
        Ok(settings) => settings,
        Err(error) => ::std::panic!("{arguments:?} with obs_lines {obs_lines:?}: Settings::from returned Err({error:?})"),
    }
}

/// The error's Debug and Display texts.
fn refused(arguments: &[&str], obs_lines: Option<&str>) -> (String, String) {
    match parse(arguments, obs_lines) {
        Ok(settings) => ::std::panic!("{arguments:?} with obs_lines {obs_lines:?}: Settings::from returned Ok({})",
            describe(&settings)),
        Err(error) => (::std::format!("{error:?}"), error.to_string()),
    }
}

fn expect_refused(arguments: &[&str], obs_lines: Option<&str>, debug: &str, display: &str) {
    ::std::assert_eq!(refused(arguments, obs_lines), (debug.to_string(), display.to_string()),
        "{arguments:?} with obs_lines {obs_lines:?}: Settings::from error (Debug, Display)");
}

fn strategy_text(strategy: &Strategy) -> String {
    match strategy {
        Strategy::Lines(count) => ::std::format!("Lines({count})"),
        Strategy::Bytes(count) => ::std::format!("Bytes({count})"),
        Strategy::LineBytes(count) => ::std::format!("LineBytes({count})"),
        Strategy::Number(kind) => ::std::format!("Number({kind:?})"),
    }
}

/// Every field except the suffix, which `layout` shows through the output names.
fn describe(settings: &Settings) -> String {
    ::std::format!(
        "prefix={:?} input={:?} filter={:?} strategy={} verbose={} separator={} elide_empty_files={} io_blksize={:?}",
        settings.prefix, settings.input, settings.filter, strategy_text(&settings.strategy), settings.verbose,
        settings.separator, settings.elide_empty_files, settings.io_blksize,
    )
}

/// The description of settings that keep every default except `filter` and `strategy`.
fn filtered_description(filter: &str, strategy: &str) -> String {
    ::std::format!(
        "prefix=\"x\" input=\"-\" filter={filter} strategy={strategy} verbose=false separator=10 elide_empty_files=false io_blksize=None"
    )
}

fn default_description(strategy: &str) -> String {
    filtered_description("None", strategy)
}

/// At most `limit` output names, in order.
fn names(settings: &Settings, limit: usize) -> Vec<OsString> {
    match FilenameIterator::new(&settings.prefix, &settings.suffix) {
        Ok(names) => names.take(limit).collect(),
        Err(error) => ::std::panic!("FilenameIterator::new: {error}"),
    }
}

/// How many output names there are (counting stops at `limit`) and the names at `indices`.
fn layout(settings: &Settings, limit: usize, indices: &[usize]) -> String {
    let all = names(settings, limit);
    let mut text = ::std::format!("{} names", all.len());
    for &index in indices {
        match all.get(index) {
            Some(name) => text.push_str(&::std::format!("; {index}: {}", name.to_string_lossy())),
            None => text.push_str(&::std::format!("; {index}: none")),
        }
    }
    text
}
'''
CASES = {
    'defaults_without_options_or_count': r'''
    let settings = accepted(&["split"], None);
    ::std::assert_eq!(describe(&settings), default_description("Lines(1000)"), "split without options");
    ::std::assert_eq!(layout(&settings, 700, &[0, 1, 25, 26, 649, 650, 651, 699]),
        "700 names; 0: xaa; 1: xab; 25: xaz; 26: xba; 649: xyz; 650: xzaaa; 651: xzaab; 699: xzabx",
        "split without options: output names");
    ''',
    'operands_are_kept_byte_for_byte': r'''
    let input = OsStr::from_bytes(b"in\xffput");
    let prefix = OsStr::from_bytes(b"out\xfe-");
    let settings = match Settings::from(&matches_of(&[OsStr::new("split"), input, prefix]), None) {
        Ok(settings) => settings,
        Err(error) => ::std::panic!("non-UTF-8 operands: Settings::from returned Err({error:?})"),
    };
    ::std::assert_eq!((settings.input.as_os_str(), settings.prefix.as_os_str()), (input, prefix), "input and prefix");
    ::std::assert_eq!(names(&settings, 2),
        [OsStr::from_bytes(b"out\xfe-aa").to_os_string(), OsStr::from_bytes(b"out\xfe-ab").to_os_string()],
        "non-UTF-8 prefix: output names");
    ::std::assert_eq!(strategy_text(&settings.strategy), "Lines(1000)", "non-UTF-8 operands: strategy");
    let dashed = accepted(&["split", "--", "-l", "-b"], None);
    ::std::assert_eq!(describe(&dashed),
        "prefix=\"-b\" input=\"-l\" filter=None strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=None",
        "operands -l and -b after --");
    let stdin = accepted(&["split", "-", "-"], None);
    ::std::assert_eq!((stdin.input.as_os_str(), layout(&stdin, 2, &[0, 1])),
        (OsStr::new("-"), "2 names; 0: -aa; 1: -ab".to_string()), "input - and prefix -");
    ''',
    'an_obsolete_count_alone_selects_lines': r'''
    for (count, strategy) in [("22", "Lines(22)"), ("1", "Lines(1)"), ("010", "Lines(8)"), ("1k", "Lines(1024)"),
                              ("99999999999999999999999", "Lines(18446744073709551615)")] {
        let settings = accepted(&["split"], Some(count));
        ::std::assert_eq!(describe(&settings), default_description(strategy), "obs_lines {count:?}");
    }
    let with_options = accepted(&["split", "-d", "--verbose", "input"], Some("12"));
    ::std::assert_eq!(describe(&with_options),
        "prefix=\"x\" input=\"input\" filter=None strategy=Lines(12) verbose=true separator=10 elide_empty_files=false io_blksize=None",
        "obs_lines 12 with -d --verbose input");
    ::std::assert_eq!(layout(&with_options, 100, &[0, 90]), "100 names; 0: x00; 90: x9000",
        "obs_lines 12 with -d: output names");
    for (count, debug) in [("0", "Strategy(Lines(ParseFailure(\"0\"), None))"),
                           ("", "Strategy(Lines(ParseFailure(\"\"), None))"),
                           ("08", "Strategy(Lines(ParseFailure(\"08\"), None))"),
                           ("x", "Strategy(Lines(ParseFailure(\"x\"), None))")] {
        expect_refused(&["split"], Some(count), debug, "split-error-invalid-number-of-lines");
    }
    ''',
    'an_obsolete_count_or_a_second_strategy_conflicts': r'''
    for arguments in [&["split", "-l", "5"][..], &["split", "-b", "5"][..], &["split", "-C", "5"][..],
                      &["split", "-n", "5"][..], &["split", "--lines=1000"][..]] {
        expect_refused(arguments, Some("5"), "Strategy(MultipleWays)", "split-error-cannot-split-more-than-one-way");
    }
    for arguments in [&["split", "-l", "1", "-b", "1"][..], &["split", "-b", "1", "-C", "1"][..],
                      &["split", "-C", "1", "-n", "1"][..], &["split", "-n", "1", "-l", "1"][..],
                      &["split", "-l", "1", "-b", "1", "-C", "1", "-n", "1"][..]] {
        expect_refused(arguments, None, "Strategy(MultipleWays)", "split-error-cannot-split-more-than-one-way");
    }
    ''',
    'explicit_sizes_select_their_strategy': r'''
    let rows: &[(&[&str], &str)] = &[
        (&["split", "-l", "1k"], "Lines(1024)"),
        (&["split", "--lines=b"], "Lines(512)"),
        (&["split", "-l", "010"], "Lines(8)"),
        (&["split", "-b", "1KB"], "Bytes(1000)"),
        (&["split", "-b", "K"], "Bytes(1024)"),
        (&["split", "-b", "2M"], "Bytes(2097152)"),
        (&["split", "-b", "0x10"], "Bytes(16)"),
        (&["split", "--bytes=0b101"], "Bytes(5)"),
        (&["split", "--bytes=99999999999999999999999"], "Bytes(18446744073709551615)"),
        (&["split", "-C", "7"], "LineBytes(7)"),
        (&["split", "--line-bytes=1kB"], "LineBytes(1000)"),
    ];
    for (arguments, strategy) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(describe(&settings), default_description(strategy), "{arguments:?}");
    }
    ''',
    'zero_or_malformed_sizes_are_refused_with_their_option': r'''
    let rows: &[(&[&str], &str, &str)] = &[
        (&["split", "-l", "0"],
         "Strategy(Lines(ParseFailure(\"0\"), Some(OptionValue { value: \"0\", short: Some('l'), long: Some(\"lines\") })))",
         "split-error-invalid-number-of-lines"),
        (&["split", "--lines=abc"],
         "Strategy(Lines(ParseFailure(\"'abc'\"), Some(OptionValue { value: \"abc\", short: Some('l'), long: Some(\"lines\") })))",
         "split-error-invalid-number-of-lines"),
        (&["split", "-l", "1.5"],
         "Strategy(Lines(InvalidSuffix(\"'1.5'\"), Some(OptionValue { value: \"1.5\", short: Some('l'), long: Some(\"lines\") })))",
         "split-error-invalid-number-of-lines"),
        (&["split", "-l", "08"],
         "Strategy(Lines(ParseFailure(\"08\"), Some(OptionValue { value: \"08\", short: Some('l'), long: Some(\"lines\") })))",
         "split-error-invalid-number-of-lines"),
        (&["split", "-b", "0"],
         "Strategy(Bytes(ParseFailure(\"0\"), Some(OptionValue { value: \"0\", short: Some('b'), long: Some(\"bytes\") })))",
         "split-error-invalid-number-of-bytes"),
        (&["split", "-b", "1x"],
         "Strategy(Bytes(InvalidSuffix(\"'1x'\"), Some(OptionValue { value: \"1x\", short: Some('b'), long: Some(\"bytes\") })))",
         "split-error-invalid-number-of-bytes"),
        (&["split", "-C", "0"],
         "Strategy(Bytes(ParseFailure(\"0\"), Some(OptionValue { value: \"0\", short: Some('C'), long: Some(\"line-bytes\") })))",
         "split-error-invalid-number-of-bytes"),
        (&["split", "--line-bytes=-5"],
         "Strategy(Bytes(ParseFailure(\"'-5'\"), Some(OptionValue { value: \"-5\", short: Some('C'), long: Some(\"line-bytes\") })))",
         "split-error-invalid-number-of-bytes"),
    ];
    for (arguments, debug, display) in rows {
        expect_refused(arguments, None, debug, display);
    }
    ''',
    'number_strategies_and_chunk_errors': r'''
    for (chunks, strategy) in [("3", "Number(Bytes(3))"), ("2/5", "Number(KthBytes(2, 5))"),
                               ("5/5", "Number(KthBytes(5, 5))"), ("l/4", "Number(Lines(4))"),
                               ("l/1/4", "Number(KthLines(1, 4))"), ("r/3", "Number(RoundRobin(3))"),
                               ("r/2/3", "Number(KthRoundRobin(2, 3))"), ("1K", "Number(Bytes(1024))")] {
        let settings = accepted(&["split", "-n", chunks], None);
        ::std::assert_eq!(describe(&settings), default_description(strategy), "-n {chunks}");
    }
    let rows: &[(&[&str], &str, &str)] = &[
        (&["split", "-n", "0"], "Strategy(NumberType(NumberOfChunks(\"0\")))", "split-error-invalid-number-of-chunks"),
        (&["split", "--number=6/5"], "Strategy(NumberType(ChunkNumber(\"6\")))", "split-error-invalid-chunk-number"),
        (&["split", "-n", "l/x"], "Strategy(NumberType(NumberOfChunks(\"x\")))", "split-error-invalid-number-of-chunks"),
        (&["split", "-n", "r/0/3"], "Strategy(NumberType(ChunkNumber(\"0\")))", "split-error-invalid-chunk-number"),
        (&["split", "-n", "l/2/1/x"], "Strategy(NumberType(NumberOfChunks(\"l/2/1/x\")))",
         "split-error-invalid-number-of-chunks"),
    ];
    for (arguments, debug, display) in rows {
        expect_refused(arguments, None, debug, display);
    }
    ''',
    'suffix_kind_start_and_width_options': r'''
    let rows: &[(&[&str], usize, &[usize], &str)] = &[
        (&["split", "-d"], 100, &[0, 1, 89, 90], "100 names; 0: x00; 1: x01; 89: x89; 90: x9000"),
        (&["split", "--numeric-suffixes"], 100, &[0, 90], "100 names; 0: x00; 90: x9000"),
        (&["split", "-x"], 300, &[0, 15, 16, 239, 240], "300 names; 0: x00; 15: x0f; 16: x10; 239: xef; 240: xf000"),
        (&["split", "--hex-suffixes"], 300, &[240], "300 names; 240: xf000"),
        (&["split", "--numeric-suffixes=7"], 200, &[0, 92, 93], "93 names; 0: x07; 92: x99; 93: none"),
        (&["split", "--hex-suffixes=a"], 300, &[0, 245], "246 names; 0: x0a; 245: xff"),
        (&["split", "-a", "1"], 100, &[0, 25], "26 names; 0: xa; 25: xz"),
        (&["split", "-a", "2"], 700, &[0, 650, 675], "676 names; 0: xaa; 650: xza; 675: xzz"),
        (&["split", "-a", "0"], 700, &[0, 650], "700 names; 0: xaa; 650: xzaaa"),
        (&["split", "-d", "-a", "1"], 100, &[0, 9], "10 names; 0: x0; 9: x9"),
        (&["split", "--suffix-length=3"], 20000, &[0, 17575], "17576 names; 0: xaaa; 17575: xzzz"),
        (&["split", "-d", "-x"], 300, &[16, 240], "300 names; 16: x10; 240: xf000"),
        (&["split", "-x", "-d"], 100, &[16, 90], "100 names; 16: x16; 90: x9000"),
        (&["split", "--numeric-suffixes=3", "-x"], 300, &[0, 240], "300 names; 0: x00; 240: xf000"),
        (&["split", "-x", "--numeric-suffixes=3"], 200, &[0, 96], "97 names; 0: x03; 96: x99"),
    ];
    for (arguments, limit, indices, expected) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!((layout(&settings, *limit, indices), strategy_text(&settings.strategy)),
            (expected.to_string(), "Lines(1000)".to_string()), "{arguments:?}: (output names, strategy)");
    }
    ''',
    'invalid_suffix_options_are_refused': r'''
    let rows: &[(&[&str], &str, &str)] = &[
        (&["split", "-a", "x"], "Suffix(NotParsable(\"x\"))", "split-error-suffix-not-parsable"),
        (&["split", "-a", "-1"], "Suffix(NotParsable(\"-1\"))", "split-error-suffix-not-parsable"),
        (&["split", "--suffix-length=4097"], "Suffix(NotParsable(\"4097\"))", "split-error-suffix-not-parsable"),
        (&["split", "--numeric-suffixes=x"], "Suffix(NotParsable(\"x\"))", "split-error-suffix-not-parsable"),
        (&["split", "--numeric-suffixes=-1"], "Suffix(NotParsable(\"-1\"))", "split-error-suffix-not-parsable"),
        (&["split", "--hex-suffixes=g"], "Suffix(NotParsable(\"g\"))", "split-error-suffix-not-parsable"),
        (&["split", "-n", "1000", "-a", "2"], "Suffix(TooSmall(3))", "split-error-suffix-too-small"),
        (&["split", "-a", "1", "-n", "27"], "Suffix(TooSmall(2))", "split-error-suffix-too-small"),
        (&["split", "--numeric-suffixes=100", "-n", "r/100"], "Suffix(TooSmall(3))", "split-error-suffix-too-small"),
        (&["split", "--additional-suffix=a/b"], "Suffix(ContainsSeparator(\"a/b\"))",
         "split-error-suffix-contains-separator"),
        (&["split", "--additional-suffix", "/"], "Suffix(ContainsSeparator(\"/\"))",
         "split-error-suffix-contains-separator"),
    ];
    for (arguments, debug, display) in rows {
        expect_refused(arguments, None, debug, display);
    }
    let widest = accepted(&["split", "-a", "4096"], None);
    let first: Vec<usize> = names(&widest, 2).iter().map(|name| name.len()).collect();
    ::std::assert_eq!(first, [4097, 4097], "-a 4096: lengths of the first two names");
    ''',
    'number_strategies_size_the_suffix_for_every_chunk': r'''
    let rows: &[(&[&str], usize, &[usize], &str)] = &[
        (&["split", "-n", "3"], 700, &[0, 675, 676], "676 names; 0: xaa; 675: xzz; 676: none"),
        (&["split", "-n", "r/27"], 700, &[0, 675], "676 names; 0: xaa; 675: xzz"),
        (&["split", "-n", "677"], 20000, &[0, 17575], "17576 names; 0: xaaa; 17575: xzzz"),
        (&["split", "-d", "-n", "l/101"], 2000, &[0, 999], "1000 names; 0: x000; 999: x999"),
        (&["split", "--numeric-suffixes=1", "-n", "100"], 2000, &[0, 998], "999 names; 0: x001; 998: x999"),
        (&["split", "-a", "0", "-n", "677"], 20000, &[0], "17576 names; 0: xaaa"),
        (&["split", "-a", "3", "-n", "5"], 20000, &[0], "17576 names; 0: xaaa"),
        (&["split", "--numeric-suffixes=100", "-n", "r/100", "-a", "3"], 2000, &[0, 899],
         "900 names; 0: x100; 899: x999"),
        (&["split", "-a", "1", "-n", "26"], 100, &[0, 25], "26 names; 0: xa; 25: xz"),
        (&["split", "-x", "-n", "2/300"], 5000, &[0, 4095], "4096 names; 0: x000; 4095: xfff"),
    ];
    for (arguments, limit, indices, expected) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(layout(&settings, *limit, indices), *expected, "{arguments:?}: output names");
    }
    ''',
    'separator_values_and_conflicts': r'''
    let rows: &[(&[&str], u8)] = &[
        (&["split", "-t", ","], b','),
        (&["split", "-t", "\\0"], 0),
        (&["split", "-t", "\u{0}"], 0),
        (&["split", "-t", "\t"], b'\t'),
        (&["split", "--separator", "\n"], b'\n'),
        (&["split", "--separator=x"], b'x'),
        (&["split", "-t", "-"], b'-'),
        (&["split", "-t", "\u{7f}"], 0x7f),
        (&["split", "-t", "a", "-t", "a", "-t", "a"], b'a'),
        (&["split", "-t", "\\0", "--separator=\\0"], 0),
    ];
    for (arguments, separator) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(describe(&settings), ::std::format!(
            "prefix=\"x\" input=\"-\" filter=None strategy=Lines(1000) verbose=false separator={separator} elide_empty_files=false io_blksize=None"),
            "{arguments:?}");
    }
    let refusals: &[(&[&str], &str, &str)] = &[
        (&["split", "-t", "\u{e9}"], "MultiCharacterSeparator(\"\u{e9}\")", "split-error-multi-character-separator"),
        (&["split", "-t", ""], "MultiCharacterSeparator(\"\")", "split-error-multi-character-separator"),
        (&["split", "-t", "\\n"], "MultiCharacterSeparator(\"\\\\n\")", "split-error-multi-character-separator"),
        (&["split", "--separator=::"], "MultiCharacterSeparator(\"::\")", "split-error-multi-character-separator"),
        (&["split", "-t", "\\0\\0"], "MultiCharacterSeparator(\"\\\\0\\\\0\")", "split-error-multi-character-separator"),
        (&["split", "-t", "ab", "-t", "ab"], "MultiCharacterSeparator(\"ab\")", "split-error-multi-character-separator"),
        (&["split", "-t", "a", "-t", "b"], "MultipleSeparatorCharacters", "split-error-multiple-separator-characters"),
        (&["split", "-t", "ab", "-t", "cd"], "MultipleSeparatorCharacters", "split-error-multiple-separator-characters"),
        (&["split", "-t", "\\0", "-t", "\u{0}"], "MultipleSeparatorCharacters",
         "split-error-multiple-separator-characters"),
        (&["split", "-t", "a", "-t", "a", "-t", "b"], "MultipleSeparatorCharacters",
         "split-error-multiple-separator-characters"),
    ];
    for (arguments, debug, display) in refusals {
        expect_refused(arguments, None, debug, display);
    }
    ''',
    'io_block_size_bounds': r'''
    for (value, size) in [("1", 1u64), ("4096", 4096), ("1K", 1024), ("512M", 536_870_912), ("536870912", 536_870_912),
                          ("0x200", 512)] {
        let argument = ::std::format!("--io-blksize={value}");
        let settings = accepted(&["split", &argument], None);
        ::std::assert_eq!(describe(&settings), ::std::format!(
            "prefix=\"x\" input=\"-\" filter=None strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=Some({size})"),
            "{argument}");
    }
    let separate = accepted(&["split", "--io-blksize", "64"], None);
    ::std::assert_eq!(separate.io_blksize, Some(64), "--io-blksize 64");
    for value in ["0", "536870913", "1G", "x", "", "99999999999999999999999", "-1"] {
        let argument = ::std::format!("--io-blksize={value}");
        expect_refused(&["split", &argument], None, &::std::format!("InvalidIOBlockSize({value:?})"),
            "split-error-invalid-io-block-size");
    }
    ''',
    'verbose_elide_and_filter_options': r'''
    let rows: &[(&[&str], &str)] = &[
        (&["split", "--verbose"],
         "prefix=\"x\" input=\"-\" filter=None strategy=Lines(1000) verbose=true separator=10 elide_empty_files=false io_blksize=None"),
        (&["split", "-e"],
         "prefix=\"x\" input=\"-\" filter=None strategy=Lines(1000) verbose=false separator=10 elide_empty_files=true io_blksize=None"),
        (&["split", "--elide-empty-files"],
         "prefix=\"x\" input=\"-\" filter=None strategy=Lines(1000) verbose=false separator=10 elide_empty_files=true io_blksize=None"),
        (&["split", "--filter=cat"],
         "prefix=\"x\" input=\"-\" filter=Some(\"cat\") strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=None"),
        (&["split", "--filter", "-x"],
         "prefix=\"x\" input=\"-\" filter=Some(\"-x\") strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=None"),
        (&["split", "--filter="],
         "prefix=\"x\" input=\"-\" filter=Some(\"\") strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=None"),
        (&["split", "--filter", "gzip > $FILE.gz"],
         "prefix=\"x\" input=\"-\" filter=Some(\"gzip > $FILE.gz\") strategy=Lines(1000) verbose=false separator=10 elide_empty_files=false io_blksize=None"),
        (&["split", "--verbose", "-e", "--filter=wc -c", "-n", "r/4", "-d", "-t", ";", "--io-blksize=8K", "in", "pre"],
         "prefix=\"pre\" input=\"in\" filter=Some(\"wc -c\") strategy=Number(RoundRobin(4)) verbose=true separator=59 elide_empty_files=true io_blksize=Some(8192)"),
    ];
    for (arguments, expected) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(describe(&settings), *expected, "{arguments:?}");
    }
    let combined = accepted(&["split", "--verbose", "-e", "--filter=wc -c", "-n", "r/4", "-d", "in", "pre"], None);
    ::std::assert_eq!(layout(&combined, 200, &[0, 99]), "100 names; 0: pre00; 99: pre99",
        "--filter with -n r/4 -d and prefix pre: output names");
    ''',
    'filter_is_refused_only_with_kth_chunk_numbers': r'''
    for arguments in [&["split", "--filter=cat", "-n", "1/2"][..], &["split", "--filter=cat", "-n", "l/1/2"][..],
                      &["split", "-n", "r/2/2", "--filter", "cat"][..], &["split", "--filter=", "--number=3/3"][..]] {
        expect_refused(arguments, None, "FilterWithKthChunkNumber", "split-error-filter-with-kth-chunk");
    }
    let rows: &[(&[&str], &str, &str)] = &[
        (&["split", "--filter=cat", "-n", "2"], "Some(\"cat\")", "Number(Bytes(2))"),
        (&["split", "--filter=cat", "-n", "l/2"], "Some(\"cat\")", "Number(Lines(2))"),
        (&["split", "--filter=cat", "-n", "r/2"], "Some(\"cat\")", "Number(RoundRobin(2))"),
        (&["split", "-n", "1/2"], "None", "Number(KthBytes(1, 2))"),
        (&["split", "-n", "l/1/2"], "None", "Number(KthLines(1, 2))"),
        (&["split", "--filter=cat", "-l", "5"], "Some(\"cat\")", "Lines(5)"),
        (&["split", "--filter=cat", "-b", "5"], "Some(\"cat\")", "Bytes(5)"),
        (&["split", "--filter=cat"], "Some(\"cat\")", "Lines(1000)"),
    ];
    for (arguments, filter, strategy) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(describe(&settings), filtered_description(filter, strategy), "{arguments:?}");
    }
    ''',
    'errors_are_reported_in_parse_order': r'''
    let rows: &[(&[&str], Option<&str>, &str)] = &[
        (&["split", "-l", "0", "-a", "x", "-t", "ab", "--io-blksize=0"], None,
         "Strategy(Lines(ParseFailure(\"0\"), Some(OptionValue { value: \"0\", short: Some('l'), long: Some(\"lines\") })))"),
        (&["split", "-l", "1", "-b", "1", "-a", "x"], None, "Strategy(MultipleWays)"),
        (&["split", "-a", "x"], Some("0"), "Strategy(Lines(ParseFailure(\"0\"), None))"),
        (&["split", "-a", "x", "-t", "ab", "--io-blksize=0"], None, "Suffix(NotParsable(\"x\"))"),
        (&["split", "-n", "1000", "-a", "2", "--additional-suffix=a/b"], None, "Suffix(TooSmall(3))"),
        (&["split", "--additional-suffix=a/b", "-t", "ab"], None, "Suffix(ContainsSeparator(\"a/b\"))"),
        (&["split", "-t", "ab", "--io-blksize=0", "--filter=cat", "-n", "1/2"], None, "MultiCharacterSeparator(\"ab\")"),
        (&["split", "-t", "a", "-t", "b", "--io-blksize=0"], None, "MultipleSeparatorCharacters"),
        (&["split", "--io-blksize=0", "--filter=cat", "-n", "1/2"], None, "InvalidIOBlockSize(\"0\")"),
    ];
    for (arguments, obs_lines, debug) in rows {
        let (got, _) = refused(arguments, *obs_lines);
        ::std::assert_eq!(got, *debug, "{arguments:?} with obs_lines {obs_lines:?}: reported error");
    }
    ''',
    'additional_suffix_is_appended_to_every_name': r'''
    let rows: &[(&[&str], &str)] = &[
        (&["split", "--additional-suffix=.txt"], "3 names; 0: xaa.txt; 1: xab.txt; 2: xac.txt"),
        (&["split", "--additional-suffix="], "3 names; 0: xaa; 1: xab; 2: xac"),
        (&["split", "--additional-suffix", "-x"], "3 names; 0: xaa-x; 1: xab-x; 2: xac-x"),
        (&["split", "-d", "--additional-suffix=.part", "in", "p-"], "3 names; 0: p-00.part; 1: p-01.part; 2: p-02.part"),
    ];
    for (arguments, expected) in rows {
        let settings = accepted(arguments, None);
        ::std::assert_eq!(layout(&settings, 3, &[0, 1, 2]), *expected, "{arguments:?}: output names");
    }
    let suffix = OsStr::from_bytes(b".\xff\\");
    let settings = match Settings::from(&matches_of(&[OsStr::new("split"), OsStr::new("--additional-suffix"), suffix]),
                                        None) {
        Ok(settings) => settings,
        Err(error) => ::std::panic!("non-UTF-8 additional suffix: Settings::from returned Err({error:?})"),
    };
    ::std::assert_eq!(names(&settings, 2),
        [OsStr::from_bytes(b"xaa.\xff\\").to_os_string(), OsStr::from_bytes(b"xab.\xff\\").to_os_string()],
        "non-UTF-8 additional suffix with a backslash: output names");
    ''',
}
