"""Supplemental cases for uu_split::number::DynamicWidthNumber::digits."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 12650
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// `DynamicWidthNumber::new(radix, current).digits()`.
fn digits_of(radix: u8, current: usize) -> ::std::vec::Vec<u8> {
    DynamicWidthNumber::new(radix, current).digits()
}

/// `width` digits: `leading`, then `width - 1` copies of `rest`.
fn leading_then(leading: u8, rest: u8, width: usize) -> ::std::vec::Vec<u8> {
    let mut digits = ::std::vec![rest; width];
    digits[0] = leading;
    digits
}

/// `width` digits: zeros, then `last`.
fn zeros_then(last: u8, width: usize) -> ::std::vec::Vec<u8> {
    let mut digits = ::std::vec![0; width];
    digits[width - 1] = last;
    digits
}

/// Advances an odometer of `radix` digits by one. When its leading digit would
/// reach `radix - 1`, it instead grows by one place and restarts at all zeros.
fn advance(odometer: &mut ::std::vec::Vec<u8>, radix: u8) {
    let mut place = odometer.len();
    loop {
        place -= 1;
        if odometer[place] + 1 < radix {
            odometer[place] += 1;
            break;
        }
        odometer[place] = 0;
    }
    if odometer[0] == radix - 1 {
        let width = odometer.len() + 1;
        odometer.clear();
        odometer.resize(width, 0);
    }
}

/// `digits_of(radix, current)`, or the text of the panic it raises.
fn outcome(radix: u8, current: usize) -> ::std::result::Result<::std::vec::Vec<u8>, ::std::string::String> {
    ::std::panic::catch_unwind(|| digits_of(radix, current)).map_err(|payload| match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<::std::string::String>().cloned().unwrap_or_default(),
    })
}
'''
CASES = {
    'binary_digits_for_currents_0_to_30': r'''
    let one = digits_of(2, 1);
    ::std::assert_eq!(one, [0, 1], "radix 2, current 1");
    let table: &[&[u8]] = &[
        &[0, 0], &[0, 1],
        &[0, 0, 0], &[0, 0, 1], &[0, 1, 0], &[0, 1, 1],
        &[0, 0, 0, 0], &[0, 0, 0, 1], &[0, 0, 1, 0], &[0, 0, 1, 1], &[0, 1, 0, 0], &[0, 1, 0, 1], &[0, 1, 1, 0], &[0, 1, 1, 1],
        &[0, 0, 0, 0, 0], &[0, 0, 0, 0, 1], &[0, 0, 0, 1, 0], &[0, 0, 0, 1, 1], &[0, 0, 1, 0, 0], &[0, 0, 1, 0, 1],
        &[0, 0, 1, 1, 0], &[0, 0, 1, 1, 1], &[0, 1, 0, 0, 0], &[0, 1, 0, 0, 1], &[0, 1, 0, 1, 0], &[0, 1, 0, 1, 1],
        &[0, 1, 1, 0, 0], &[0, 1, 1, 0, 1], &[0, 1, 1, 1, 0], &[0, 1, 1, 1, 1],
        &[0, 0, 0, 0, 0, 0],
    ];
    for (current, digits) in table.iter().enumerate() {
        ::std::assert_eq!(digits_of(2, current), *digits, "radix 2, current {current}");
    }
    ''',
    'decimal_place_boundaries_from_5_to_19_places': r'''
    let last_of_19 = digits_of(10, 9_999_999_999_999_999_989);
    ::std::assert_eq!(last_of_19, leading_then(8, 9, 19), "radix 10, current 10^19 - 11");
    for places in 4..=18u32 {
        let width = places as usize;
        let boundary = 10usize.pow(places) - 10;
        ::std::assert_eq!(digits_of(10, boundary - 1), leading_then(8, 9, width), "radix 10, current 10^{places} - 11");
        ::std::assert_eq!(digits_of(10, boundary), zeros_then(0, width + 1), "radix 10, current 10^{places} - 10");
        ::std::assert_eq!(digits_of(10, boundary + 1), zeros_then(1, width + 1), "radix 10, current 10^{places} - 9");
    }
    ''',
    'hexadecimal_place_boundaries_from_5_to_16_places': r'''
    let last_of_16 = digits_of(16, usize::MAX - 16);
    ::std::assert_eq!(last_of_16, leading_then(14, 15, 16), "radix 16, current 2^64 - 17");
    for places in 4..=15u32 {
        let width = places as usize;
        let boundary = (1usize << (4 * places)) - 16;
        ::std::assert_eq!(digits_of(16, boundary - 1), leading_then(14, 15, width), "radix 16, current 16^{places} - 17");
        ::std::assert_eq!(digits_of(16, boundary), zeros_then(0, width + 1), "radix 16, current 16^{places} - 16");
        ::std::assert_eq!(digits_of(16, boundary + 1), zeros_then(1, width + 1), "radix 16, current 16^{places} - 15");
    }
    ''',
    'alphabetic_place_boundaries_from_4_to_13_places': r'''
    let last_of_13 = digits_of(26, 2_481_152_873_203_736_549);
    ::std::assert_eq!(last_of_13, leading_then(24, 25, 13), "radix 26, current 26^13 - 27");
    for places in 3..=12u32 {
        let width = places as usize;
        let boundary = 26usize.pow(places) - 26;
        ::std::assert_eq!(digits_of(26, boundary - 1), leading_then(24, 25, width), "radix 26, current 26^{places} - 27");
        ::std::assert_eq!(digits_of(26, boundary), zeros_then(0, width + 1), "radix 26, current 26^{places} - 26");
        ::std::assert_eq!(digits_of(26, boundary + 1), zeros_then(1, width + 1), "radix 26, current 26^{places} - 25");
    }
    ''',
    'first_three_places_for_every_radix_from_2_to_255': r'''
    let first = digits_of(255, 254);
    ::std::assert_eq!(first, [0, 254], "radix 255, current 254");
    for radix in 2..=u8::MAX {
        let r = usize::from(radix);
        ::std::assert_eq!(digits_of(radix, 0), [0, 0], "radix {radix}, current 0");
        ::std::assert_eq!(digits_of(radix, r - 1), [0, radix - 1], "radix {radix}, current {}", r - 1);
        ::std::assert_eq!(digits_of(radix, r * r - r - 1), [radix - 2, radix - 1], "radix {radix}, current {}", r * r - r - 1);
        ::std::assert_eq!(digits_of(radix, r * r - r), [0, 0, 0], "radix {radix}, current {}", r * r - r);
        ::std::assert_eq!(digits_of(radix, r * r - r + 1), [0, 0, 1], "radix {radix}, current {}", r * r - r + 1);
        ::std::assert_eq!(digits_of(radix, r * r * r - r - 1), [radix - 2, radix - 1, radix - 1],
            "radix {radix}, current {}", r * r * r - r - 1);
        ::std::assert_eq!(digits_of(radix, r * r * r - r), [0, 0, 0, 0], "radix {radix}, current {}", r * r * r - r);
        if radix > 2 {
            ::std::assert_eq!(digits_of(radix, r), [1, 0], "radix {radix}, current {r}");
        }
    }
    ''',
    'currents_0_to_70000_match_the_growing_odometer': r'''
    let first = digits_of(36, 35);
    ::std::assert_eq!(first, [0, 35], "radix 36, current 35");
    for radix in [2u8, 3, 4, 7, 10, 16, 26, 36, 255] {
        let mut odometer = ::std::vec![0u8, 0];
        for current in 0..=70_000usize {
            ::std::assert_eq!(digits_of(radix, current), odometer, "radix {radix}, current {current}");
            advance(&mut odometer, radix);
        }
    }
    ''',
    'calls_leave_the_number_unchanged_and_repeat_exactly': r'''
    let number = DynamicWidthNumber::new(26, 17_549);
    let first = number.digits();
    ::std::assert_eq!(first, [24, 25, 25], "radix 26, current 17549");
    let second = number.digits();
    ::std::assert_eq!(second, first, "radix 26, current 17549, second call");
    ::std::assert_eq!((number.radix, number.current), (26, 17_549), "radix and current after two calls");
    let copy = number.clone();
    ::std::assert_eq!(copy.digits(), first, "clone of radix 26, current 17549");
    ::std::assert_eq!((number.radix, number.current), (26, 17_549), "radix and current after the clone's call");
    ''',
    'largest_values_below_the_overflow_threshold_have_exact_digits': r'''
    let binary = digits_of(2, usize::MAX - 2);
    ::std::assert_eq!(binary, leading_then(0, 1, 64), "radix 2, current usize::MAX - 2");
    ::std::assert_eq!(digits_of(3, 12_157_665_459_056_928_797), leading_then(1, 2, 40), "radix 3, current 3^40 - 4");
    ::std::assert_eq!(digits_of(255, 17_878_103_347_812_890_369), leading_then(253, 254, 8), "radix 255, current 255^8 - 256");
    let table: &[(u8, usize, &[u8])] = &[
        (10, 1_234_567_890_123_456_789, &[0, 2, 3, 4, 5, 6, 7, 8, 9, 0, 1, 2, 3, 4, 5, 6, 7, 9, 9]),
        (16, 0x0123_4567_89ab_cdef, &[0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 15]),
        (26, 1_000_000_000_000_000_000, &[9, 12, 11, 20, 23, 8, 13, 10, 4, 2, 14, 10, 14]),
    ];
    for &(radix, current, digits) in table {
        ::std::assert_eq!(digits_of(radix, current), digits, "radix {radix}, current {current}");
    }
    ''',
    'overflow_threshold_values_panic_with_debug_assertions_and_wrap_without': r'''
    let below = digits_of(10, 9_999_999_999_999_999_988);
    let mut expected_below = leading_then(8, 9, 19);
    expected_below[18] = 8;
    ::std::assert_eq!(below, expected_below, "radix 10, current 10^19 - 12");
    let past: [(u8, usize, ::std::vec::Vec<u8>); 5] = [
        (10, 9_999_999_999_999_999_990, zeros_then(0, 20)),
        (10, usize::MAX, ::std::vec![0, 8, 4, 4, 6, 7, 4, 4, 0, 7, 3, 7, 0, 9, 5, 5, 1, 6, 2, 5]),
        (26, 2_481_152_873_203_736_550, zeros_then(0, 14)),
        (26, usize::MAX, ::std::vec![0, 0, 0, 14, 15, 23, 11, 6, 5, 1, 8, 19, 18, 6, 4, 25]),
        (255, usize::MAX, ::std::vec![0, 8, 28, 56, 70, 56, 28, 9, 0]),
    ];
    for (radix, current, wrapped) in past {
        let expected = if ::std::cfg!(debug_assertions) {
            Err(::std::string::String::from("attempt to multiply with overflow"))
        } else {
            Ok(wrapped)
        };
        ::std::assert_eq!(outcome(radix, current), expected, "radix {radix}, current {current}");
    }
    ''',
    'displays_and_number_digits_use_these_digits': r'''
    let number = DynamicWidthNumber::new(26, 1_000_000);
    ::std::assert_eq!(number.digits(), [1, 4, 23, 8, 14], "radix 26, current 1000000");
    ::std::assert_eq!(number.to_string(), "zzzbexio", "radix 26, current 1000000 suffix");
    let shown: [(u8, usize, &str); 5] = [
        (10, 123_456, "9999023466"),
        (16, 1 << 32, "fffffff000000010"),
        (10, 9_999_999_999_999_999_989, "999999999999999998999999999999999999"),
        (2, 6, "\0\0\0\0\0\0"),
        (3, 20, "\0\0\0\0"),
    ];
    for (radix, current, suffix) in shown {
        ::std::assert_eq!(DynamicWidthNumber::new(radix, current).to_string(), suffix, "radix {radix}, current {current} suffix");
    }
    let wrapped = Number::DynamicWidth(DynamicWidthNumber::new(16, 4_000));
    ::std::assert_eq!(wrapped.digits(), [14, 11, 0], "Number::DynamicWidth(new(16, 4000)) digits");
    ''',
}
