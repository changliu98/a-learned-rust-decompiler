"""Supplemental cases for uu_dd::calc_bsize."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 53120
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const MAX: usize = usize::MAX;

fn expect(ibs: usize, obs: usize, expected: usize, label: &str) {
    ::std::assert_eq!(calc_bsize(ibs, obs), expected, "{label}: calc_bsize({ibs}, {obs})");
}

/// The least common multiple in 128-bit arithmetic: 0 when a size is 0, `usize::MAX` when it is larger.
fn wide_lcm(ibs: usize, obs: usize) -> usize {
    if ibs == 0 || obs == 0 {
        return 0;
    }
    let (mut a, mut b) = (ibs as u128, obs as u128);
    while b != 0 {
        (a, b) = (b, a % b);
    }
    let lcm = (ibs as u128 / a) * (obs as u128);
    if lcm > MAX as u128 { MAX } else { lcm as usize }
}

fn panic_text(payload: &(dyn ::std::any::Any + Send)) -> Option<String> {
    match payload.downcast_ref::<&'static str>() {
        Some(text) => Some((*text).to_string()),
        None => payload.downcast_ref::<String>().cloned(),
    }
}
'''
CASES = {
    'a_zero_size_on_either_side_gives_zero': r'''
    ::std::assert_eq!(calc_bsize(0, 512), 0, "calc_bsize(0, 512)");
    ::std::assert_eq!(calc_bsize(512, 0), 0, "calc_bsize(512, 0)");
    for size in [1, 2, 3, 7, 512, 4096, 65_535, 1 << 32, (1 << 32) + 1, 1 << 63, MAX - 1, MAX] {
        expect(0, size, 0, "ibs 0");
        expect(size, 0, 0, "obs 0");
    }
    ''',
    'zero_by_zero_panics_dividing_by_zero': r'''
    ::std::assert_eq!(calc_bsize(4, 6), 12, "calc_bsize(4, 6)");
    let payload = match ::std::panic::catch_unwind(|| calc_bsize(0, 0)) {
        Ok(size) => ::std::panic!("calc_bsize(0, 0) returned {size}"),
        Err(payload) => payload,
    };
    ::std::assert_eq!(panic_text(&*payload).as_deref(), Some("attempt to divide by zero"),
        "calc_bsize(0, 0) panic message");
    ::std::assert_eq!(calc_bsize(6, 4), 12, "calc_bsize(6, 4) after the panic");
    ''',
    'products_saturate_exactly_past_usize_max': r'''
    ::std::assert_eq!(calc_bsize(1 << 32, (1 << 32) + 1), MAX, "2^32 and 2^32 + 1");
    expect((1 << 32) + 1, 1 << 32, MAX, "2^32 + 1 and 2^32");
    expect((1 << 32) - 1, (1 << 32) + 1, MAX, "2^32 - 1 and 2^32 + 1, product equal to usize::MAX");
    expect((1 << 32) + 1, (1 << 32) - 1, MAX, "2^32 + 1 and 2^32 - 1, product equal to usize::MAX");
    expect((1 << 32) - 1, 1 << 32, 0xffff_ffff_0000_0000, "2^32 - 1 and 2^32");
    expect((1 << 63) - 1, 2, MAX - 1, "2^63 - 1 and 2");
    expect((1 << 63) + 1, 2, MAX, "2^63 + 1 and 2");
    expect(3, MAX / 3, MAX, "3 and usize::MAX / 3, product equal to usize::MAX");
    expect(MAX / 3, 3, MAX, "usize::MAX / 3 and 3, product equal to usize::MAX");
    expect(MAX, 3, MAX, "usize::MAX and its divisor 3");
    expect(MAX, MAX, MAX, "usize::MAX twice");
    expect(MAX, MAX - 1, MAX, "usize::MAX and usize::MAX - 1");
    expect(MAX - 1, MAX, MAX, "usize::MAX - 1 and usize::MAX");
    expect(MAX - 1, 2, MAX - 1, "usize::MAX - 1 and its divisor 2");
    expect(1 << 63, 3 << 61, MAX, "2^63 and 3 * 2^61");
    expect(3 << 62, 1 << 63, MAX, "3 * 2^62 and 2^63");
    expect(3 << 62, 3, 3 << 62, "3 * 2^62 and its divisor 3");
    expect(1 << 62, 1 << 62, 1 << 62, "2^62 twice");
    ''',
    'powers_of_two_give_the_larger_power': r'''
    ::std::assert_eq!(calc_bsize(1 << 9, 1 << 12), 1 << 12, "2^9 and 2^12");
    for i in 0..usize::BITS {
        for j in 0..usize::BITS {
            expect(1 << i, 1 << j, 1 << i.max(j), &::std::format!("2^{i} and 2^{j}"));
        }
    }
    ''',
    'pairs_with_shared_factors_give_their_least_common_multiple': r'''
    ::std::assert_eq!(calc_bsize(12, 18), 36, "calc_bsize(12, 18)");
    for (ibs, obs, expected) in [
        (18, 12, 36),
        (6, 10, 30),
        (10, 6, 30),
        (9, 12, 36),
        (1000, 1024, 128_000),
        (1024, 1000, 128_000),
        (4096, 1536, 12_288),
        (1536, 4096, 12_288),
        (1_000_000, 1_048_576, 16_384_000_000),
        (1_048_576, 1_000_000, 16_384_000_000),
        (1_741_824, 27_713_664, 1_551_965_184),
        (27_713_664, 1_741_824, 1_551_965_184),
        (65_536, 65_535, 4_294_901_760),
        (30_030, 7_429, 223_092_870),
        (510_510, 9_699_690, 9_699_690),
        (7, 7, 7),
        (1, 1, 1),
    ] {
        expect(ibs, obs, expected, "least common multiple table");
    }
    ''',
    'sizes_up_to_128_give_the_least_common_multiple': r'''
    ::std::assert_eq!(calc_bsize(100, 128), 3200, "calc_bsize(100, 128)");
    for ibs in 0..=128 {
        for obs in 0..=128 {
            if ibs != 0 || obs != 0 {
                expect(ibs, obs, wide_lcm(ibs, obs), "sizes 0 to 128");
            }
        }
    }
    ''',
    'consecutive_sizes_give_their_product_until_it_saturates': r'''
    ::std::assert_eq!(calc_bsize(511, 512), 261_632, "calc_bsize(511, 512)");
    for n in [1usize, 2, 3, 100, 4095, 65_535, 1 << 20, (1 << 31) + 7, (1 << 32) - 2, (1 << 32) - 1] {
        expect(n, n + 1, n * (n + 1), "n and n + 1");
        expect(n + 1, n, n * (n + 1), "n + 1 and n");
    }
    for n in [1usize << 32, (1 << 32) + 1, 1 << 40, 1 << 62, MAX - 1] {
        expect(n, n + 1, MAX, "n and n + 1, product above usize::MAX");
        expect(n + 1, n, MAX, "n + 1 and n, product above usize::MAX");
    }
    ''',
    'a_size_dividing_the_other_gives_the_larger': r'''
    ::std::assert_eq!(calc_bsize(512, 1 << 20), 1 << 20, "calc_bsize(512, 2^20)");
    for small in [1usize, 2, 3, 5, 7, 512, 1000, 4096, 6_700_417] {
        for factor in 1usize..=40 {
            let large = small * factor;
            expect(small, large, large, &::std::format!("{small} and {factor} * {small}"));
            expect(large, small, large, &::std::format!("{factor} * {small} and {small}"));
        }
    }
    for divisor in [1usize, 3, 5, 15, 17, 255, 257, 641, 65_535, 65_537, 6_700_417, MAX / 641] {
        expect(divisor, MAX, MAX, "a divisor of usize::MAX and usize::MAX");
        expect(MAX, divisor, MAX, "usize::MAX and a divisor of it");
        expect(divisor, MAX / divisor, MAX, "a divisor of usize::MAX and its cofactor");
    }
    ''',
}
