"""Supplemental cases for uu_dd::make_linux_iflags."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 16258
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// IFlags field names in declaration order: bit `i` of a mask sets field `i`.
const FIELDS: [&str; 16] = [
    "cio", "direct", "directory", "dsync", "sync", "nocache", "nonblock", "noatime",
    "noctty", "nofollow", "nolinks", "binary", "text", "fullblock", "count_bytes", "skip_bytes",
];

/// The fields with an open(2) flag, and that flag.
const MAPPED: [(&str, ::libc::c_int); 8] = [
    ("direct", ::libc::O_DIRECT),
    ("directory", ::libc::O_DIRECTORY),
    ("dsync", ::libc::O_DSYNC),
    ("noatime", ::libc::O_NOATIME),
    ("noctty", ::libc::O_NOCTTY),
    ("nofollow", ::libc::O_NOFOLLOW),
    ("nonblock", ::libc::O_NONBLOCK),
    ("sync", ::libc::O_SYNC),
];

/// The fields without an open(2) flag.
const UNMAPPED: [&str; 8] = ["cio", "nocache", "nolinks", "binary", "text", "fullblock", "count_bytes", "skip_bytes"];

fn flags(mask: u32) -> IFlags {
    let set = |field: u32| mask & (1 << field) != 0;
    IFlags {
        cio: set(0),
        direct: set(1),
        directory: set(2),
        dsync: set(3),
        sync: set(4),
        nocache: set(5),
        nonblock: set(6),
        noatime: set(7),
        noctty: set(8),
        nofollow: set(9),
        nolinks: set(10),
        binary: set(11),
        text: set(12),
        fullblock: set(13),
        count_bytes: set(14),
        skip_bytes: set(15),
    }
}

fn mask_of(names: &[&str]) -> u32 {
    let mut mask = 0;
    for name in names {
        match FIELDS.iter().position(|field| field == name) {
            Some(index) => mask |= 1 << index,
            None => ::std::panic!("IFlags has no field {name}"),
        }
    }
    mask
}

fn field_names(mask: u32) -> String {
    let set: Vec<&str> = (0..FIELDS.len()).filter(|&index| mask & (1 << index) != 0).map(|index| FIELDS[index]).collect();
    if set.is_empty() { String::from("no field set") } else { set.join("+") }
}

fn expect(mask: u32, expected: Option<::libc::c_int>) {
    ::std::assert_eq!(make_linux_iflags(&flags(mask)), expected, "IFlags with {}", field_names(mask));
}
'''
CASES = {
    'each_mapped_field_alone_gives_its_open_flag': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags { direct: true, ..IFlags::default() }), Some(::libc::O_DIRECT),
        "IFlags with direct");
    for (name, flag) in MAPPED {
        expect(mask_of(&[name]), Some(flag));
    }
    for (name, value) in [
        ("direct", 0o40000),
        ("directory", 0o200000),
        ("dsync", 0o10000),
        ("noatime", 0o1000000),
        ("noctty", 0o400),
        ("nofollow", 0o400000),
        ("nonblock", 0o4000),
        ("sync", 0o4010000),
    ] {
        expect(mask_of(&[name]), Some(value));
    }
    ''',
    'fields_without_an_open_flag_give_none': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags { fullblock: true, ..IFlags::default() }), None, "IFlags with fullblock");
    for name in UNMAPPED {
        expect(mask_of(&[name]), None);
    }
    for (index, first) in UNMAPPED.iter().enumerate() {
        for second in &UNMAPPED[index + 1..] {
            expect(mask_of(&[*first, *second]), None);
        }
    }
    expect(mask_of(&UNMAPPED), None);
    ''',
    'fields_without_an_open_flag_leave_the_result_unchanged': r'''
    ::std::assert_eq!(
        make_linux_iflags(&IFlags { nofollow: true, count_bytes: true, skip_bytes: true, ..IFlags::default() }),
        Some(::libc::O_NOFOLLOW), "IFlags with nofollow+count_bytes+skip_bytes");
    for (mapped, flag) in MAPPED {
        for unmapped in UNMAPPED {
            expect(mask_of(&[mapped, unmapped]), Some(flag));
        }
        expect(mask_of(&[mapped]) | mask_of(&UNMAPPED), Some(flag));
    }
    ''',
    'sync_gives_o_sync_which_contains_the_o_dsync_bit': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags { sync: true, ..IFlags::default() }), Some(0o4010000), "IFlags with sync");
    expect(mask_of(&["dsync"]), Some(0o10000));
    expect(mask_of(&["sync", "dsync"]), Some(0o4010000));
    expect(mask_of(&["sync", "dsync", "direct"]), Some(0o4050000));
    expect(mask_of(&["dsync", "nonblock"]), Some(0o14000));
    expect(mask_of(&["sync", "nonblock"]), Some(0o4014000));
    expect(mask_of(&["sync", "cio", "nocache"]), Some(0o4010000));
    ''',
    'pairs_of_mapped_fields_give_the_bitwise_or_of_their_flags': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags { noatime: true, noctty: true, ..IFlags::default() }),
        Some(::libc::O_NOATIME | ::libc::O_NOCTTY), "IFlags with noatime+noctty");
    for (index, (first, first_flag)) in MAPPED.iter().enumerate() {
        for (second, second_flag) in &MAPPED[index + 1..] {
            expect(mask_of(&[*first, *second]), Some(*first_flag | *second_flag));
        }
    }
    ''',
    'all_fields_together_give_every_mapped_flag': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags {
        cio: true,
        direct: true,
        directory: true,
        dsync: true,
        sync: true,
        nocache: true,
        nonblock: true,
        noatime: true,
        noctty: true,
        nofollow: true,
        nolinks: true,
        binary: true,
        text: true,
        fullblock: true,
        count_bytes: true,
        skip_bytes: true,
    }), Some(0x17_5900), "IFlags with every field");
    let every_mapped = ::libc::O_DIRECT | ::libc::O_DIRECTORY | ::libc::O_DSYNC | ::libc::O_NOATIME
        | ::libc::O_NOCTTY | ::libc::O_NOFOLLOW | ::libc::O_NONBLOCK | ::libc::O_SYNC;
    let mapped: Vec<&str> = MAPPED.iter().map(|(name, _)| *name).collect();
    expect(mask_of(&mapped), Some(every_mapped));
    expect(mask_of(&mapped), Some(0x17_5900));
    expect(mask_of(&FIELDS), Some(every_mapped));
    ''',
    'every_subset_of_the_mapped_fields_gives_the_bitwise_or_of_their_flags': r'''
    ::std::assert_eq!(make_linux_iflags(&IFlags { direct: true, directory: true, nonblock: true, ..IFlags::default() }),
        Some(::libc::O_DIRECT | ::libc::O_DIRECTORY | ::libc::O_NONBLOCK), "IFlags with direct+directory+nonblock");
    for subset in 0u32..1 << MAPPED.len() {
        let mut chosen = Vec::new();
        let mut bits = 0;
        for (index, (name, flag)) in MAPPED.iter().enumerate() {
            if subset & (1 << index) != 0 {
                chosen.push(*name);
                bits |= *flag;
            }
        }
        let expected = if bits == 0 { None } else { Some(bits) };
        expect(mask_of(&chosen), expected);
        expect(mask_of(&chosen) | mask_of(&UNMAPPED), expected);
    }
    ''',
    'every_combination_of_the_sixteen_fields': r'''
    ::std::assert_eq!(make_linux_iflags(&flags(0xffff)), Some(0x17_5900), "IFlags with every field");
    let table: Vec<(u32, ::libc::c_int)> = MAPPED.iter().map(|&(name, flag)| (mask_of(&[name]), flag)).collect();
    for mask in 0..1u32 << FIELDS.len() {
        let bits = table.iter().filter(|(bit, _)| mask & bit != 0).fold(0, |bits: ::libc::c_int, (_, flag)| bits | *flag);
        expect(mask, if bits == 0 { None } else { Some(bits) });
    }
    ''',
}
