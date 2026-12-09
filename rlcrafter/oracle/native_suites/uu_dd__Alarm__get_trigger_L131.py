"""Supplemental cases for uu_dd::Alarm::get_trigger."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 4181
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const ORDER: ::std::sync::atomic::Ordering = ::std::sync::atomic::Ordering::SeqCst;

type Trigger = ::std::sync::Arc<::std::sync::atomic::AtomicU8>;

/// An alarm on a new trigger holding `value`, with no background thread, and a second handle on that trigger.
fn alarm_with(value: u8) -> (Alarm, Trigger) {
    let trigger: Trigger = ::std::sync::Arc::new(::std::sync::atomic::AtomicU8::new(value));
    (Alarm { trigger: ::std::sync::Arc::clone(&trigger) }, trigger)
}

/// Another alarm on the same trigger.
fn sharing(trigger: &Trigger) -> Alarm {
    Alarm { trigger: ::std::sync::Arc::clone(trigger) }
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
    'returns_each_stored_value_and_stores_none': r'''
    let (alarm, trigger) = alarm_with(u8::MAX);
    let read = alarm.get_trigger();
    ::std::assert_eq!(read, u8::MAX, "get_trigger() with 255 stored");
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_NONE, "stored value after get_trigger() with 255 stored");
    for value in 0..=u8::MAX {
        trigger.store(value, ORDER);
        let read = alarm.get_trigger();
        ::std::assert_eq!(read, value, "get_trigger() with {value} stored");
        ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_NONE, "stored value after get_trigger() with {value} stored");
    }
    ''',
    'calls_after_a_read_return_none_until_a_value_is_stored': r'''
    let (alarm, trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let reads = [alarm.get_trigger(), alarm.get_trigger(), alarm.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_TIMER, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
        "three get_trigger() calls with TIMER stored");
    for value in [ALARM_TRIGGER_SIGNAL, 3, 0x7f, 0x80, 0xfe] {
        trigger.store(value, ORDER);
        let reads = [alarm.get_trigger(), alarm.get_trigger(), alarm.get_trigger()];
        ::std::assert_eq!(reads, [value, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
            "three get_trigger() calls with {value} stored");
    }
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_NONE, "stored value after the calls");
    ''',
    'only_the_first_reader_of_a_shared_trigger_sees_the_event': r'''
    let (first, trigger) = alarm_with(ALARM_TRIGGER_SIGNAL);
    let second = sharing(&trigger);
    let third = sharing(&trigger);
    let read = second.get_trigger();
    ::std::assert_eq!(read, ALARM_TRIGGER_SIGNAL, "second alarm with SIGNAL stored");
    ::std::assert_eq!([first.get_trigger(), third.get_trigger()], [ALARM_TRIGGER_NONE; 2],
        "first and third alarms after the second read SIGNAL");
    trigger.store(ALARM_TRIGGER_TIMER, ORDER);
    ::std::assert_eq!([third.get_trigger(), second.get_trigger(), first.get_trigger()],
        [ALARM_TRIGGER_TIMER, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
        "third, second and first alarms in turn with TIMER stored");
    trigger.store(0x99, ORDER);
    ::std::assert_eq!([first.get_trigger(), first.get_trigger(), second.get_trigger()],
        [0x99, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
        "first, first and second alarms in turn with 153 stored");
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_NONE, "stored value after the reads");
    ''',
    'keeps_the_trigger_allocation_and_reference_counts': r'''
    let (alarm, trigger) = alarm_with(0xa5);
    let watcher = ::std::sync::Arc::downgrade(&trigger);
    let read = alarm.get_trigger();
    ::std::assert_eq!(read, 0xa5, "get_trigger() with 165 stored");
    for call in 0..1000 {
        ::std::assert_eq!(alarm.get_trigger(), ALARM_TRIGGER_NONE, "get_trigger() call {call} with NONE stored");
    }
    ::std::assert!(::std::sync::Arc::ptr_eq(&alarm.trigger, &trigger), "alarm trigger allocation after the calls");
    ::std::assert_eq!(::std::sync::Arc::strong_count(&trigger), 2, "strong references after the calls");
    ::std::assert_eq!(::std::sync::Arc::weak_count(&trigger), 1, "weak references after the calls");
    ::std::mem::drop(alarm);
    ::std::assert_eq!(::std::sync::Arc::strong_count(&trigger), 1, "strong references after dropping the alarm");
    ::std::mem::drop(trigger);
    ::std::assert_eq!(watcher.strong_count(), 0, "strong references after dropping every handle");
    ::std::assert!(watcher.upgrade().is_none(), "trigger allocation after dropping every handle");
    ''',
    'returns_the_value_stored_last_before_each_call': r'''
    let (alarm, trigger) = alarm_with(ALARM_TRIGGER_NONE);
    let initial = alarm.get_trigger();
    ::std::assert_eq!(initial, ALARM_TRIGGER_NONE, "get_trigger() with NONE stored");
    let sequences: [&[u8]; 7] = [&[1], &[2], &[2, 1], &[1, 2], &[9, 0], &[0, 9], &[255, 254, 253]];
    let mut reads = ::std::vec::Vec::new();
    for stores in sequences {
        for &value in stores {
            trigger.store(value, ORDER);
        }
        reads.push((alarm.get_trigger(), trigger.load(ORDER)));
    }
    ::std::assert_eq!(reads, [(1, 0), (2, 0), (1, 0), (2, 0), (0, 0), (9, 0), (253, 0)],
        "get_trigger() and the stored value after the stores [1], [2], [2, 1], [1, 2], [9, 0], [0, 9] and [255, 254, 253]");
    ''',
    'reads_the_signal_set_by_manual_trigger_over_a_timer_event': r'''
    let (alarm, trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let timer = alarm.get_trigger();
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_NONE, "stored value after get_trigger() with TIMER stored");
    trigger.store(ALARM_TRIGGER_TIMER, ORDER);
    alarm.manual_trigger();
    let reads = [timer, alarm.get_trigger(), alarm.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_TIMER, ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE],
        "get_trigger() with TIMER stored, then two get_trigger() calls after manual_trigger() with TIMER stored");
    alarm.manual_trigger();
    alarm.manual_trigger();
    let reads = [alarm.get_trigger(), alarm.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE],
        "two get_trigger() calls after two manual_trigger() calls");
    ''',
    'each_alarm_reads_and_resets_only_its_own_trigger': r'''
    let (left, left_trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let (right, right_trigger) = alarm_with(ALARM_TRIGGER_SIGNAL);
    let left_read = left.get_trigger();
    ::std::assert_eq!(left_read, ALARM_TRIGGER_TIMER, "first alarm with TIMER stored");
    ::std::assert_eq!(right_trigger.load(ORDER), ALARM_TRIGGER_SIGNAL, "second trigger after the first alarm's read");
    let right_read = right.get_trigger();
    ::std::assert_eq!(right_read, ALARM_TRIGGER_SIGNAL, "second alarm with SIGNAL stored");
    ::std::assert_eq!(left_trigger.load(ORDER), ALARM_TRIGGER_NONE, "first trigger after both reads");
    left_trigger.store(0x5a, ORDER);
    ::std::assert_eq!(right.get_trigger(), ALARM_TRIGGER_NONE, "second alarm after 90 was stored in the first trigger");
    ::std::assert_eq!(left_trigger.load(ORDER), 0x5a, "first trigger after the second alarm's read");
    let alarms: ::std::vec::Vec<(Alarm, Trigger)> = (0..8).map(|index| alarm_with(index * 31)).collect();
    let reads: ::std::vec::Vec<u8> = alarms.iter().map(|(alarm, _)| alarm.get_trigger()).collect();
    ::std::assert_eq!(reads, [0, 31, 62, 93, 124, 155, 186, 217], "eight alarms holding 0, 31, ..., 217");
    let stored: ::std::vec::Vec<u8> = alarms.iter().map(|(_, trigger)| trigger.load(ORDER)).collect();
    ::std::assert_eq!(stored, [ALARM_TRIGGER_NONE; 8], "eight triggers after their reads");
    ''',
    'matches_a_swap_model_over_a_long_sequence': r'''
    let (first, trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let second = sharing(&trigger);
    let (separate, separate_trigger) = alarm_with(ALARM_TRIGGER_SIGNAL);
    let read = first.get_trigger();
    ::std::assert_eq!(read, ALARM_TRIGGER_TIMER, "first alarm with TIMER stored");
    let mut shared_model = ALARM_TRIGGER_NONE;
    let mut separate_model = ALARM_TRIGGER_SIGNAL;
    let mut state = 0x9e37_79b9_7f4a_7c15_u64;
    for step in 0..4096 {
        let random = advance(&mut state);
        let value = (random >> 8) as u8;
        match random % 5 {
            0 => {
                trigger.store(value, ORDER);
                shared_model = value;
            }
            1 => {
                separate_trigger.store(value, ORDER);
                separate_model = value;
            }
            2 => {
                ::std::assert_eq!(first.get_trigger(), shared_model, "step {step}: first alarm on the shared trigger");
                shared_model = ALARM_TRIGGER_NONE;
            }
            3 => {
                ::std::assert_eq!(second.get_trigger(), shared_model, "step {step}: second alarm on the shared trigger");
                shared_model = ALARM_TRIGGER_NONE;
            }
            _ => {
                ::std::assert_eq!(separate.get_trigger(), separate_model, "step {step}: alarm on a separate trigger");
                separate_model = ALARM_TRIGGER_NONE;
            }
        }
    }
    ::std::assert_eq!(trigger.load(ORDER), shared_model, "shared trigger after the sequence");
    ::std::assert_eq!(separate_trigger.load(ORDER), separate_model, "separate trigger after the sequence");
    ''',
}
