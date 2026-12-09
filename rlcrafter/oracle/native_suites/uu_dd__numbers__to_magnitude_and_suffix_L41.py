"""Supplemental cases for uu_dd::numbers::to_magnitude_and_suffix."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/numbers.rs'
START = 1138
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const INDEX_PANIC: &str = "index out of bounds: the len is 9 but the index is 9";

/// Formats every listed n and reports each text that differs from its listed text.
fn assert_texts(suffix_type: SuffixType, cases: &[(u128, &str)], label: &str) {
    let mut wrong = Vec::new();
    for &(n, listed) in cases {
        let text = to_magnitude_and_suffix(n, suffix_type);
        if text != listed {
            wrong.push(::std::format!("{n} -> {text:?}, listed {listed:?}"));
        }
    }
    ::std::assert!(wrong.is_empty(), "{label}: {}", wrong.join("; "));
}

/// The returned text, or the text of the panic the call raised.
fn outcome(n: u128, suffix_type: SuffixType) -> Result<String, String> {
    ::std::panic::catch_unwind(move || to_magnitude_and_suffix(n, suffix_type)).map_err(|payload| {
        match payload.downcast::<String>() {
            Ok(text) => *text,
            Err(payload) => match payload.downcast::<&'static str>() {
                Ok(text) => (*text).to_string(),
                Err(_) => String::from("<panic payload that is not text>"),
            },
        }
    })
}
'''
CASES = {
    'iec_byte_counts_print_one_decimal_below_ten_and_whole_numbers_to_1023': r'''
    assert_texts(SuffixType::Iec, &[
        (0, "0.0 B"),
        (1, "1.0 B"),
        (2, "2.0 B"),
        (9, "9.0 B"),
        (10, "10 B"),
        (99, "99 B"),
        (512, "512 B"),
        (999, "999 B"),
        (1_000, "1000 B"),
        (1_023, "1023 B"),
    ], "Iec bytes");
    ''',
    'si_byte_counts_print_one_decimal_below_ten_and_whole_numbers_to_999': r'''
    assert_texts(SuffixType::Si, &[
        (2, "2.0 B"),
        (9, "9.0 B"),
        (10, "10 B"),
        (11, "11 B"),
        (99, "99 B"),
        (500, "500 B"),
        (998, "998 B"),
    ], "Si bytes");
    ''',
    'every_si_power_prints_1_0_with_its_suffix': r'''
    assert_texts(SuffixType::Si, &[
        (1_000, "1.0 kB"),
        (1_000_000, "1.0 MB"),
        (1_000_000_000, "1.0 GB"),
        (1_000_000_000_000, "1.0 TB"),
        (1_000_000_000_000_000, "1.0 PB"),
        (1_000_000_000_000_000_000, "1.0 EB"),
        (1_000_000_000_000_000_000_000, "1.0 ZB"),
        (1_000_000_000_000_000_000_000_000, "1.0 YB"),
    ], "Si powers of 1000");
    ''',
    'every_iec_power_prints_1_0_with_its_suffix': r'''
    assert_texts(SuffixType::Iec, &[
        (1_024, "1.0 KiB"),
        (1_048_576, "1.0 MiB"),
        (1_073_741_824, "1.0 GiB"),
        (1_099_511_627_776, "1.0 TiB"),
        (1_125_899_906_842_624, "1.0 PiB"),
        (1_152_921_504_606_846_976, "1.0 EiB"),
        (1_180_591_620_717_411_303_424, "1.0 ZiB"),
        (1_208_925_819_614_629_174_706_176, "1.0 YiB"),
    ], "Iec powers of 1024");
    ''',
    'largest_value_of_every_unit_prints_999_or_1023': r'''
    assert_texts(SuffixType::Si, &[
        (999_000, "999 kB"),
        (999_000_000, "999 MB"),
        (999_000_000_000, "999 GB"),
        (999_000_000_000_000, "999 TB"),
        (999_000_000_000_000_000, "999 PB"),
        (999_000_000_000_000_000_000, "999 EB"),
        (999_000_000_000_000_000_000_000, "999 ZB"),
        (999_000_000_000_000_000_000_000_000, "999 YB"),
    ], "Si, 999 times each base");
    assert_texts(SuffixType::Iec, &[
        (1_047_552, "1023 KiB"),
        (1_072_693_248, "1023 MiB"),
        (1_098_437_885_952, "1023 GiB"),
        (1_124_800_395_214_848, "1023 TiB"),
        (1_151_795_604_700_004_352, "1023 PiB"),
        (1_179_438_699_212_804_456_448, "1023 EiB"),
        (1_207_745_227_993_911_763_402_752, "1023 ZiB"),
        (1_236_731_113_465_765_645_724_418_048, "1023 YiB"),
    ], "Iec, 1023 times each base");
    ''',
    'one_decimal_ties_round_to_the_even_digit': r'''
    assert_texts(SuffixType::Iec, &[
        (1_280, "1.2 KiB"),
        (1_792, "1.8 KiB"),
        (2_304, "2.2 KiB"),
        (2_816, "2.8 KiB"),
        (5_376, "5.2 KiB"),
        (9_472, "9.2 KiB"),
        (9_984, "9.8 KiB"),
        (1_310_720, "1.2 MiB"),
        (1_511_157_274_518_286_468_382_720, "1.2 YiB"),
    ], "Iec quotients k + 0.25 and k + 0.75");
    assert_texts(SuffixType::Si, &[
        (1_250, "1.2 kB"),
        (1_750, "1.8 kB"),
        (2_250, "2.2 kB"),
        (9_750, "9.8 kB"),
        (1_250_000, "1.2 MB"),
        (1_750_000, "1.8 MB"),
        (1_250_000_000, "1.2 GB"),
        (9_750_000_000, "9.8 GB"),
        (1_250_000_000_000_000_000_000, "1.2 ZB"),
    ], "Si quotients k + 0.25 and k + 0.75");
    ''',
    'whole_number_halves_round_away_from_zero': r'''
    assert_texts(SuffixType::Iec, &[
        (10_752, "11 KiB"),
        (11_776, "12 KiB"),
        (12_800, "13 KiB"),
        (13_824, "14 KiB"),
        (101_888, "100 KiB"),
        (1_023_488, "1000 KiB"),
        (1_047_040, "1023 KiB"),
        (11_010_048, "11 MiB"),
        (12_058_624, "12 MiB"),
    ], "Iec quotients k + 0.5");
    assert_texts(SuffixType::Si, &[
        (10_500, "11 kB"),
        (11_500, "12 kB"),
        (12_500, "13 kB"),
        (99_500, "100 kB"),
        (100_500, "101 kB"),
        (998_500, "999 kB"),
        (10_500_000, "11 MB"),
        (998_500_000, "999 MB"),
    ], "Si quotients k + 0.5");
    ''',
    'quotients_just_below_ten_print_10_0': r'''
    assert_texts(SuffixType::Si, &[
        (9_949, "9.9 kB"),
        (9_950, "9.9 kB"),
        (9_951, "10.0 kB"),
        (9_999, "10.0 kB"),
        (10_000, "10 kB"),
        (10_499, "10 kB"),
        (9_949_999, "9.9 MB"),
        (9_950_000, "9.9 MB"),
        (9_950_001, "10.0 MB"),
    ], "Si quotients near 10");
    assert_texts(SuffixType::Iec, &[
        (10_188, "9.9 KiB"),
        (10_189, "10.0 KiB"),
        (10_239, "10.0 KiB"),
        (10_240, "10 KiB"),
        (10_751, "10 KiB"),
    ], "Iec quotients near 10");
    ''',
    'quotients_are_computed_in_f64': r'''
    assert_texts(SuffixType::Si, &[
        (18_446_744_073_709_551_615, "18 EB"),
        (18_446_744_073_709_551_616, "18 EB"),
        (9_007_199_254_740_993, "9.0 PB"),
        (100_000_000_000_000_000_000, "100 EB"),
        (1_250_000_000_000_000_000_000_000, "1.3 YB"),
        (1_750_000_000_000_000_000_000_000, "1.8 YB"),
        (70_000_000_000_000_000_000_000_001, "70 YB"),
        (123_456_789_000_000_000_000_000_000, "123 YB"),
    ], "Si large values");
    assert_texts(SuffixType::Iec, &[
        (18_446_744_073_709_551_615, "16 EiB"),
        (18_446_744_073_709_551_616, "16 EiB"),
        (9_007_199_254_740_993, "8.0 PiB"),
        (100_000_000_000_000_000_000, "87 EiB"),
        (70_000_000_000_000_000_000_000_001, "58 YiB"),
        (123_456_789_000_000_000_000_000_000, "102 YiB"),
    ], "Iec large values");
    ''',
    'ordinary_values_in_both_unit_systems': r'''
    let values: [u128; 5] = [123_456_789, 1_234_567_890, 98_765_432_109_876, 1_770_887_431_076_116_955_136, 5_123];
    let first = (to_magnitude_and_suffix(values[0], SuffixType::Si), to_magnitude_and_suffix(values[0], SuffixType::Iec));
    ::std::assert_eq!(first, (String::from("123 MB"), String::from("118 MiB")), "123456789 as (Si, Iec)");
    let listed: [(&str, &str); 5] = [
        ("123 MB", "118 MiB"),
        ("1.2 GB", "1.1 GiB"),
        ("99 TB", "90 TiB"),
        ("1.8 ZB", "1.5 ZiB"),
        ("5.1 kB", "5.0 KiB"),
    ];
    for (n, (si, iec)) in values.iter().zip(listed) {
        let texts = (to_magnitude_and_suffix(*n, SuffixType::Si), to_magnitude_and_suffix(*n, SuffixType::Iec));
        ::std::assert_eq!(texts, (String::from(si), String::from(iec)), "{n} as (Si, Iec)");
    }
    ''',
    'values_beyond_the_yotta_units_panic_with_an_index_error': r'''
    let first = outcome(999_000_000_000_000_000_000_000_001, SuffixType::Si);
    ::std::assert_eq!(first, Err(String::from(INDEX_PANIC)), "Si 999 * 10^24 + 1");
    let cases: [(&str, u128, SuffixType); 5] = [
        ("Si 10^27", 1_000_000_000_000_000_000_000_000_000, SuffixType::Si),
        ("Si u128::MAX", u128::MAX, SuffixType::Si),
        ("Iec 1023 * 2^80 + 1", 1_236_731_113_465_765_645_724_418_049, SuffixType::Iec),
        ("Iec 2^90", 1_237_940_039_285_380_274_899_124_224, SuffixType::Iec),
        ("Iec u128::MAX", u128::MAX, SuffixType::Iec),
    ];
    for (label, n, suffix_type) in cases {
        ::std::assert_eq!(outcome(n, suffix_type), Err(String::from(INDEX_PANIC)), "{label}");
    }
    let last = outcome(1_236_731_113_465_765_645_724_418_048, SuffixType::Iec);
    ::std::assert_eq!(last, Ok(String::from("1023 YiB")), "Iec 1023 * 2^80 after the panics");
    ''',
}
