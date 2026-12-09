"""Supplemental cases for uu_split::number::FixedWidthNumber::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 7533
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The text of `Overflow` while no localization is set up.
const OVERFLOW: &str = "split-error-overflow";

/// `FixedWidthNumber::new(radix, width, start)` as the fields it holds, or the text of its error.
fn made(radix: u8, width: usize, start: usize) -> ::std::result::Result<(u8, usize, usize), String> {
    match FixedWidthNumber::new(radix, width, start) {
        Ok(number) => Ok((number.radix, number.width, number.current)),
        Err(error) => Err(error.to_string()),
    }
}

/// Asserts that `FixedWidthNumber::new(radix, width, start)` holds exactly these fields.
fn accepted(radix: u8, width: usize, start: usize) {
    ::std::assert_eq!(made(radix, width, start), Ok((radix, width, start)),
        "FixedWidthNumber::new({radix}, {width}, {start})");
}

/// Asserts that `FixedWidthNumber::new(radix, width, start)` returns `Err(Overflow)`.
fn rejected(radix: u8, width: usize, start: usize) {
    ::std::assert_eq!(made(radix, width, start), Err(String::from(OVERFLOW)),
        "FixedWidthNumber::new({radix}, {width}, {start})");
}

/// radix^width as a 128-bit value, or 2^64 once it exceeds every usize.
fn power_bound(radix: u8, width: usize) -> u128 {
    let limit = 1u128 << 64;
    if radix <= 1 {
        return if radix == 1 || width == 0 { 1 } else { 0 };
    }
    let mut power = 1u128;
    for _ in 0..width {
        power *= u128::from(radix);
        if power >= limit {
            return limit;
        }
    }
    power
}

/// The next value of a xorshift64 sequence.
fn advance(state: &mut u64) -> u64 {
    *state ^= *state << 13;
    *state ^= *state >> 7;
    *state ^= *state << 17;
    *state
}
'''
CASES = {
    'starts_below_the_radix_power_are_held_with_radix_and_width': r'''
    let first = made(10, 4, 1234);
    ::std::assert_eq!(first, Ok((10, 4, 1234)), "FixedWidthNumber::new(10, 4, 1234)");
    let table: [(u8, usize, usize); 16] = [
        (10, 4, 9999), (16, 3, 0xabc), (16, 3, 0xfff), (26, 4, 456_975), (26, 5, 12_345),
        (2, 8, 128), (2, 8, 255), (36, 2, 1295), (7, 5, 16_806), (3, 40, 12_157_665_459_056_928_800),
        (255, 1, 254), (200, 3, 7_999_999), (10, 19, 9_999_999_999_999_999_999),
        (16, 16, usize::MAX), (26, 14, usize::MAX), (2, 64, usize::MAX),
    ];
    for (radix, width, start) in table {
        accepted(radix, width, start);
    }
    ''',
    'starts_at_or_above_the_radix_power_are_rejected': r'''
    let first = made(10, 4, 10_000);
    ::std::assert_eq!(first, Err(String::from(OVERFLOW)), "FixedWidthNumber::new(10, 4, 10000)");
    let table: [(u8, usize, usize); 16] = [
        (10, 4, 10_001), (16, 3, 0x1000), (26, 4, 456_976), (2, 8, 256), (36, 2, 1296),
        (7, 5, 16_807), (3, 40, 12_157_665_459_056_928_801), (255, 1, 255), (200, 3, 8_000_000),
        (10, 19, 10_000_000_000_000_000_000), (10, 19, usize::MAX), (16, 15, usize::MAX),
        (26, 13, usize::MAX), (2, 63, usize::MAX), (255, 8, usize::MAX), (10, 1, usize::MAX),
    ];
    for (radix, width, start) in table {
        rejected(radix, width, start);
    }
    ''',
    'decimal_hexadecimal_and_alphabetic_limits_at_every_width': r'''
    let first = made(16, 15, (1 << 60) - 1);
    ::std::assert_eq!(first, Ok((16, 15, (1 << 60) - 1)), "FixedWidthNumber::new(16, 15, 1152921504606846975)");
    for radix in [10u8, 16, 26] {
        for width in 1..=21 {
            let bound = power_bound(radix, width);
            if let Ok(top) = usize::try_from(bound - 1) {
                accepted(radix, width, top);
            }
            if let Ok(over) = usize::try_from(bound) {
                rejected(radix, width, over);
            }
        }
    }
    ''',
    'binary_limits_at_every_bit_width': r'''
    let first = made(2, 63, (1 << 63) - 1);
    ::std::assert_eq!(first, Ok((2, 63, (1 << 63) - 1)), "FixedWidthNumber::new(2, 63, 9223372036854775807)");
    for width in 1..=63 {
        let power: usize = 1 << width;
        accepted(2, width, power >> 1);
        accepted(2, width, power - 1);
        rejected(2, width, power);
    }
    rejected(2, 63, usize::MAX);
    accepted(2, 64, usize::MAX);
    ''',
    'radices_from_128_to_255_accept_the_starts_below_their_powers': r'''
    let first = made(255, 8, 17_878_103_347_812_890_624);
    ::std::assert_eq!(first, Ok((255, 8, 17_878_103_347_812_890_624)),
        "FixedWidthNumber::new(255, 8, 17878103347812890624)");
    rejected(255, 8, 17_878_103_347_812_890_625);
    accepted(255, 9, usize::MAX);
    accepted(128, 9, (1 << 63) - 1);
    rejected(128, 9, 1 << 63);
    accepted(128, 10, usize::MAX);
    for radix in 128..=255u8 {
        let radix_value = usize::from(radix);
        accepted(radix, 1, radix_value - 1);
        rejected(radix, 1, radix_value);
        accepted(radix, 2, radix_value * radix_value - 1);
        rejected(radix, 2, radix_value * radix_value);
    }
    ''',
    'zero_width_accepts_only_a_zero_start_for_every_radix': r'''
    let first = made(0, 0, 0);
    ::std::assert_eq!(first, Ok((0, 0, 0)), "FixedWidthNumber::new(0, 0, 0)");
    for radix in 0..=255u8 {
        accepted(radix, 0, 0);
        for start in [1, 2, 255, 1 << 32, usize::MAX] {
            rejected(radix, 0, start);
        }
    }
    ''',
    'zero_start_is_accepted_for_every_nonzero_radix_and_width': r'''
    let first = made(1, usize::MAX, 0);
    ::std::assert_eq!(first, Ok((1, usize::MAX, 0)), "FixedWidthNumber::new(1, usize::MAX, 0)");
    for radix in 1..=255u8 {
        for width in [1, 2, 3, 64, 1 << 32, usize::MAX - 1, usize::MAX] {
            accepted(radix, width, 0);
        }
    }
    ''',
    'radix_one_accepts_only_a_zero_start': r'''
    let first = made(1, 3, 1);
    ::std::assert_eq!(first, Err(String::from(OVERFLOW)), "FixedWidthNumber::new(1, 3, 1)");
    for width in [0, 1, 2, 64, 1000] {
        accepted(1, width, 0);
        for start in [1, 2, 26, usize::MAX] {
            rejected(1, width, start);
        }
    }
    ''',
    'widths_beyond_the_largest_power_accept_any_start_and_keep_the_width': r'''
    let first = made(10, (1 << 32) + 5, usize::MAX);
    ::std::assert_eq!(first, Ok((10, (1 << 32) + 5, usize::MAX)), "FixedWidthNumber::new(10, 4294967301, usize::MAX)");
    for radix in [2u8, 3, 10, 16, 26, 128, 255] {
        for width in [64, 65, 1 << 32, (1 << 32) + 1, 1 << 63, usize::MAX - 1, usize::MAX] {
            for start in [1, 12_345, 1 << 63, usize::MAX - 1, usize::MAX] {
                accepted(radix, width, start);
            }
        }
    }
    ''',
    'accepted_numbers_display_and_list_the_digits_of_their_start': r'''
    let first = FixedWidthNumber::new(26, 3, 27);
    let number = first.expect("FixedWidthNumber::new(26, 3, 27) returned Err");
    ::std::assert_eq!((number.to_string(), number.digits()), (String::from("abb"), ::std::vec![0, 1, 1]),
        "display and digits of FixedWidthNumber::new(26, 3, 27)");
    let table: [(u8, usize, usize, &str, &[u8]); 7] = [
        (10, 5, 42, "00042", &[0, 0, 0, 4, 2]),
        (10, 1, 0, "0", &[0]),
        (10, 3, 909, "909", &[9, 0, 9]),
        (16, 4, 0xbeef, "beef", &[11, 14, 14, 15]),
        (16, 6, 0xff00, "00ff00", &[0, 0, 15, 15, 0, 0]),
        (26, 1, 25, "z", &[25]),
        (26, 4, 456_975, "zzzz", &[25, 25, 25, 25]),
    ];
    for (radix, width, start, text, digits) in table {
        let number = FixedWidthNumber::new(radix, width, start)
            .unwrap_or_else(|_| ::std::panic!("FixedWidthNumber::new({radix}, {width}, {start}) returned Err"));
        ::std::assert_eq!((number.to_string(), number.digits()), (String::from(text), digits.to_vec()),
            "display and digits of FixedWidthNumber::new({radix}, {width}, {start})");
    }
    ''',
    'pseudo_random_arguments_follow_the_radix_power_limit': r'''
    let first = made(37, 12, 6_582_952_005_840_035_280);
    ::std::assert_eq!(first, Ok((37, 12, 6_582_952_005_840_035_280)),
        "FixedWidthNumber::new(37, 12, 6582952005840035280)");
    rejected(37, 12, 6_582_952_005_840_035_281);
    let mut state = 0x2545_f491_4f6c_dd1d_u64;
    for _ in 0..20_000 {
        let draw = advance(&mut state);
        let bits = advance(&mut state);
        let radix = (draw % 255) as u8 + 1;
        let width = ((draw >> 8) % 70) as usize;
        let bound = power_bound(radix, width);
        let start = if draw >> 63 == 0 {
            (bits >> ((draw >> 16) % 64)) as usize
        } else {
            usize::try_from((bound + u128::from(bits % 5)).saturating_sub(2)).unwrap_or(usize::MAX)
        };
        let expected = if (start as u128) < bound { Ok((radix, width, start)) } else { Err(String::from(OVERFLOW)) };
        ::std::assert_eq!(made(radix, width, start), expected, "FixedWidthNumber::new({radix}, {width}, {start})");
    }
    ''',
}
