"""Supplemental cases for uu_split::number::map_digit."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 13491
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The characters `map_digit` returns for `radix` and each digit in `digits`, in order.
fn mapped(radix: u8, digits: ::std::ops::RangeInclusive<u8>) -> ::std::string::String {
    digits.map(|d| map_digit(radix, d)).collect()
}

/// The characters whose code points are the bytes in `bytes`, in order.
fn code_points(bytes: ::std::ops::RangeInclusive<u8>) -> ::std::string::String {
    bytes.map(|byte| byte as char).collect()
}

/// The character `map_digit(radix, d)` returns, or the text of the panic it raises.
fn outcome(radix: u8, d: u8) -> ::std::result::Result<char, ::std::string::String> {
    ::std::panic::catch_unwind(|| map_digit(radix, d)).map_err(|payload| match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<::std::string::String>().cloned().unwrap_or_default(),
    })
}
'''
CASES = {
    'decimal_radix_maps_digits_0_to_9_to_ascii_digits': r'''
    let five = map_digit(10, 5);
    ::std::assert_eq!(five, '5', "map_digit(10, 5)");
    ::std::assert_eq!(mapped(10, 0..=9), "0123456789", "map_digit(10, 0..=9)");
    ''',
    'hexadecimal_radix_maps_digits_0_to_15_to_lowercase_hex_digits': r'''
    let eleven = map_digit(16, 11);
    ::std::assert_eq!(eleven, 'b', "map_digit(16, 11)");
    ::std::assert_eq!(mapped(16, 0..=15), "0123456789abcdef", "map_digit(16, 0..=15)");
    ''',
    'alphabetic_radix_maps_digits_0_to_25_to_lowercase_letters': r'''
    let thirteen = map_digit(26, 13);
    ::std::assert_eq!(thirteen, 'n', "map_digit(26, 13)");
    ::std::assert_eq!(mapped(26, 0..=25), "abcdefghijklmnopqrstuvwxyz", "map_digit(26, 0..=25)");
    ''',
    'decimal_radix_digits_10_to_207_continue_from_ascii_colon': r'''
    let ten = map_digit(10, 10);
    ::std::assert_eq!(ten, ':', "map_digit(10, 10)");
    for (d, expected) in [(16u8, '@'), (17, 'A'), (42, 'Z'), (49, 'a'), (74, 'z'), (78, '~'), (79, '\u{7f}'), (80, '\u{80}')] {
        ::std::assert_eq!(map_digit(10, d), expected, "map_digit(10, {d})");
    }
    ::std::assert_eq!(mapped(10, 10..=207), code_points(58..=255), "map_digit(10, 10..=207)");
    ''',
    'hexadecimal_radix_digits_16_to_168_continue_after_f': r'''
    let sixteen = map_digit(16, 16);
    ::std::assert_eq!(sixteen, 'g', "map_digit(16, 16)");
    for (d, expected) in [(35u8, 'z'), (36, '{'), (39, '~'), (40, '\u{7f}'), (41, '\u{80}'), (168, '\u{ff}')] {
        ::std::assert_eq!(map_digit(16, d), expected, "map_digit(16, {d})");
    }
    ::std::assert_eq!(mapped(16, 10..=168), code_points(97..=255), "map_digit(16, 10..=168)");
    ''',
    'alphabetic_radix_digits_26_to_158_continue_after_z': r'''
    let twenty_six = map_digit(26, 26);
    ::std::assert_eq!(twenty_six, '{', "map_digit(26, 26)");
    for (d, expected) in [(29u8, '~'), (30, '\u{7f}'), (31, '\u{80}'), (158, '\u{ff}')] {
        ::std::assert_eq!(map_digit(26, d), expected, "map_digit(26, {d})");
    }
    ::std::assert_eq!(mapped(26, 0..=158), code_points(97..=255), "map_digit(26, 0..=158)");
    ''',
    'radices_other_than_10_16_and_26_map_every_digit_to_nul': r'''
    let eleven = map_digit(11, 1);
    ::std::assert_eq!(eleven, '\0', "map_digit(11, 1)");
    let nul = "\0".repeat(256);
    for radix in 0..=u8::MAX {
        if radix == 10 || radix == 16 || radix == 26 {
            continue;
        }
        ::std::assert_eq!(mapped(radix, 0..=u8::MAX), nul, "map_digit({radix}, 0..=255)");
    }
    ''',
    'sums_past_255_panic_with_debug_assertions_and_wrap_modulo_256_without': r'''
    let last = map_digit(10, 207);
    ::std::assert_eq!(last, '\u{ff}', "map_digit(10, 207)");
    if ::std::cfg!(debug_assertions) {
        for (radix, d) in [(10u8, 208u8), (10, 255), (16, 169), (16, 255), (26, 159), (26, 255)] {
            ::std::assert_eq!(outcome(radix, d), Err(::std::string::String::from("attempt to add with overflow")),
                "map_digit({radix}, {d}) with debug assertions");
        }
    } else {
        ::std::assert_eq!(mapped(10, 208..=255), code_points(0..=47), "map_digit(10, 208..=255) without debug assertions");
        ::std::assert_eq!(mapped(16, 169..=255), code_points(0..=86), "map_digit(16, 169..=255) without debug assertions");
        ::std::assert_eq!(mapped(26, 159..=255), code_points(0..=96), "map_digit(26, 159..=255) without debug assertions");
    }
    ''',
    'number_displays_are_built_from_the_mapped_digits': r'''
    let fourteen = map_digit(16, 14);
    ::std::assert_eq!(fourteen, 'e', "map_digit(16, 14)");
    let fixed: [(u8, usize, usize, &str); 5] = [
        (16, 6, 0xbeef, "00beef"), (16, 2, 0xa5, "a5"), (26, 3, 17_575, "zzz"), (26, 4, 0, "aaaa"), (10, 5, 4_321, "04321"),
    ];
    for (radix, width, value, expected) in fixed {
        let number = FixedWidthNumber::new(radix, width, value).unwrap();
        ::std::assert_eq!(number.to_string(), expected, "FixedWidthNumber::new({radix}, {width}, {value})");
    }
    let dynamic: [(u8, usize, &str); 4] = [
        (16, 0xab, "ab"), (16, 65_519, "ffefff"), (10, 123_456, "9999023466"), (26, 1_000_000, "zzzbexio"),
    ];
    for (radix, start, expected) in dynamic {
        ::std::assert_eq!(DynamicWidthNumber::new(radix, start).to_string(), expected,
            "DynamicWidthNumber::new({radix}, {start})");
    }
    ''',
}
