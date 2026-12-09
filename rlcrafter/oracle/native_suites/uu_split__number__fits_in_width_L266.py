"""Supplemental cases for uu_split::number::fits_in_width."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 9459
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// Asserts the answer of `fits_in_width(radix, width, value)`.
fn check_fit(radix: u8, width: usize, value: usize, expected: bool) {
    ::std::assert_eq!(fits_in_width(radix, width, value), expected, "fits_in_width({radix}, {width}, {value})");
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

/// The text of a caught panic payload.
fn panic_text(payload: &(dyn ::std::any::Any + ::std::marker::Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        return (*text).to_string();
    }
    if let Some(text) = payload.downcast_ref::<String>() {
        return text.clone();
    }
    String::from("<panic payload that is not text>")
}
'''
CASES = {
    'decimal_widths_hold_the_values_below_each_power_of_ten': r'''
    let first = fits_in_width(10, 19, 9_999_999_999_999_999_999);
    ::std::assert_eq!(first, true, "fits_in_width(10, 19, 9999999999999999999)");
    let mut power: usize = 1;
    for width in 1..=19 {
        power *= 10;
        check_fit(10, width, power / 10, true);
        check_fit(10, width, power - 1, true);
        check_fit(10, width, power, false);
        check_fit(10, width, power + 1, false);
    }
    check_fit(10, 19, usize::MAX, false);
    check_fit(10, 20, usize::MAX, true);
    check_fit(10, 21, usize::MAX, true);
    ''',
    'hexadecimal_widths_hold_the_values_below_each_power_of_sixteen': r'''
    let first = fits_in_width(16, 15, (1 << 60) - 1);
    ::std::assert_eq!(first, true, "fits_in_width(16, 15, 1152921504606846975)");
    for width in 1..=15 {
        let power: usize = 1 << (4 * width);
        check_fit(16, width, power >> 4, true);
        check_fit(16, width, power - 1, true);
        check_fit(16, width, power, false);
        check_fit(16, width, power + 1, false);
    }
    check_fit(16, 15, usize::MAX, false);
    check_fit(16, 16, 1 << 63, true);
    check_fit(16, 16, usize::MAX, true);
    check_fit(16, 17, usize::MAX, true);
    ''',
    'alphabetic_widths_hold_the_values_below_each_power_of_twenty_six': r'''
    let first = fits_in_width(26, 13, 2_481_152_873_203_736_575);
    ::std::assert_eq!(first, true, "fits_in_width(26, 13, 2481152873203736575)");
    let powers: [usize; 13] = [
        26, 676, 17_576, 456_976, 11_881_376, 308_915_776, 8_031_810_176, 208_827_064_576,
        5_429_503_678_976, 141_167_095_653_376, 3_670_344_486_987_776, 95_428_956_661_682_176,
        2_481_152_873_203_736_576,
    ];
    for (index, power) in powers.into_iter().enumerate() {
        let width = index + 1;
        check_fit(26, width, power - 1, true);
        check_fit(26, width, power, false);
        check_fit(26, width + 1, power, true);
    }
    check_fit(26, 13, usize::MAX, false);
    check_fit(26, 14, usize::MAX, true);
    ''',
    'binary_widths_hold_the_values_below_each_power_of_two': r'''
    let first = fits_in_width(2, 63, (1 << 63) - 1);
    ::std::assert_eq!(first, true, "fits_in_width(2, 63, 9223372036854775807)");
    for width in 1..=63 {
        let power: usize = 1 << width;
        check_fit(2, width, power >> 1, true);
        check_fit(2, width, power - 1, true);
        check_fit(2, width, power, false);
        check_fit(2, width, power | 1, false);
    }
    check_fit(2, 63, usize::MAX, false);
    check_fit(2, 64, 1 << 63, true);
    check_fit(2, 64, usize::MAX, true);
    check_fit(2, 65, usize::MAX, true);
    ''',
    'radices_from_128_to_255_hold_the_values_below_their_powers': r'''
    let first = fits_in_width(255, 8, 17_878_103_347_812_890_624);
    ::std::assert_eq!(first, true, "fits_in_width(255, 8, 17878103347812890624)");
    let tables: [(u8, &[usize]); 3] = [
        (128, &[128, 16_384, 2_097_152, 268_435_456, 34_359_738_368, 4_398_046_511_104,
                562_949_953_421_312, 72_057_594_037_927_936, 9_223_372_036_854_775_808]),
        (200, &[200, 40_000, 8_000_000, 1_600_000_000, 320_000_000_000, 64_000_000_000_000,
                12_800_000_000_000_000, 2_560_000_000_000_000_000]),
        (255, &[255, 65_025, 16_581_375, 4_228_250_625, 1_078_203_909_375, 274_941_996_890_625,
                70_110_209_207_109_375, 17_878_103_347_812_890_625]),
    ];
    for (radix, powers) in tables {
        for (index, &power) in powers.iter().enumerate() {
            check_fit(radix, index + 1, power - 1, true);
            check_fit(radix, index + 1, power, false);
        }
        check_fit(radix, powers.len(), usize::MAX, false);
        check_fit(radix, powers.len() + 1, usize::MAX, true);
    }
    for radix in 128..=255u8 {
        let radix_value = usize::from(radix);
        check_fit(radix, 1, radix_value - 1, true);
        check_fit(radix, 1, radix_value, false);
        check_fit(radix, 2, radix_value * radix_value - 1, true);
        check_fit(radix, 2, radix_value * radix_value, false);
    }
    ''',
    'zero_width_holds_only_zero_for_every_radix': r'''
    let first = fits_in_width(0, 0, 0);
    ::std::assert_eq!(first, true, "fits_in_width(0, 0, 0)");
    for radix in 0..=255u8 {
        check_fit(radix, 0, 0, true);
        for value in [1, 2, 255, 256, 1 << 32, usize::MAX] {
            check_fit(radix, 0, value, false);
        }
    }
    ''',
    'zero_fits_every_positive_width_for_every_nonzero_radix': r'''
    let first = fits_in_width(1, usize::MAX, 0);
    ::std::assert_eq!(first, true, "fits_in_width(1, usize::MAX, 0)");
    for radix in 1..=255u8 {
        for width in [1, 2, 3, 64, 65, 1 << 32, usize::MAX - 1, usize::MAX] {
            check_fit(radix, width, 0, true);
        }
    }
    ''',
    'radix_one_holds_only_zero_at_any_width': r'''
    let first = fits_in_width(1, 1, 1);
    ::std::assert_eq!(first, false, "fits_in_width(1, 1, 1)");
    for width in [0, 1, 2, 3, 64, 1000, 65_536] {
        check_fit(1, width, 0, true);
        for value in [1, 2, 9, 255, 1 << 40, usize::MAX] {
            check_fit(1, width, value, false);
        }
    }
    ''',
    'widths_beyond_the_largest_power_hold_every_value': r'''
    let first = fits_in_width(2, usize::MAX, usize::MAX);
    ::std::assert_eq!(first, true, "fits_in_width(2, usize::MAX, usize::MAX)");
    for radix in 2..=255u8 {
        for width in [64, 65, 100, 1 << 32, (1 << 32) + 1, 1 << 63, usize::MAX - 1, usize::MAX] {
            for value in [1, 1 << 63, usize::MAX - 1, usize::MAX] {
                check_fit(radix, width, value, true);
            }
        }
    }
    ''',
    'every_radix_and_width_is_bounded_by_the_radix_power': r'''
    let first = fits_in_width(3, 40, 12_157_665_459_056_928_800);
    ::std::assert_eq!(first, true, "fits_in_width(3, 40, 12157665459056928800)");
    check_fit(3, 40, 12_157_665_459_056_928_801, false);
    for radix in 2..=255u8 {
        for width in 0..=66 {
            let bound = power_bound(radix, width);
            for wide in [bound.saturating_sub(2), bound - 1, bound, bound + 1] {
                if let Ok(value) = usize::try_from(wide) {
                    check_fit(radix, width, value, wide < bound);
                }
            }
        }
    }
    ''',
    'pseudo_random_arguments_follow_the_radix_power_bound': r'''
    let first = fits_in_width(37, 12, 6_582_952_005_840_035_280);
    ::std::assert_eq!(first, true, "fits_in_width(37, 12, 6582952005840035280)");
    check_fit(37, 12, 6_582_952_005_840_035_281, false);
    let mut state = 0x9e37_79b9_7f4a_7c15_u64;
    for _ in 0..20_000 {
        let draw = advance(&mut state);
        let bits = advance(&mut state);
        let radix = (draw % 255) as u8 + 1;
        let width = ((draw >> 8) % 70) as usize;
        let bound = power_bound(radix, width);
        let value = if draw >> 63 == 0 {
            (bits >> ((draw >> 16) % 64)) as usize
        } else {
            usize::try_from((bound + u128::from(bits % 5)).saturating_sub(2)).unwrap_or(usize::MAX)
        };
        check_fit(radix, width, value, (value as u128) < bound);
    }
    ''',
    'radix_zero_with_a_positive_width_panics_dividing_by_zero': r'''
    let caught = ::std::panic::catch_unwind(|| fits_in_width(0, 1, 7));
    let outcome = caught.map_err(|payload| panic_text(&*payload));
    ::std::assert_eq!(outcome, Err(String::from("attempt to divide by zero")), "fits_in_width(0, 1, 7)");
    for width in [1, 2, 64, usize::MAX] {
        for value in [0, 1, 255, usize::MAX] {
            let caught = ::std::panic::catch_unwind(move || fits_in_width(0, width, value));
            let outcome = caught.map_err(|payload| panic_text(&*payload));
            ::std::assert_eq!(outcome, Err(String::from("attempt to divide by zero")),
                "fits_in_width(0, {width}, {value})");
        }
    }
    ''',
}
