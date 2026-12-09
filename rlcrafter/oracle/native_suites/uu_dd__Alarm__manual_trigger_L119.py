"""Supplemental cases for uu_dd::Alarm::manual_trigger."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 3946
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
    'stores_signal_over_every_prior_value': r'''
    let (alarm, trigger) = alarm_with(u8::MAX);
    alarm.manual_trigger();
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_SIGNAL, "stored value after manual_trigger() with 255 stored");
    for value in 0..=u8::MAX {
        trigger.store(value, ORDER);
        alarm.manual_trigger();
        ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_SIGNAL,
            "stored value after manual_trigger() with {value} stored");
    }
    ''',
    'replaces_a_pending_value_with_one_signal': r'''
    let (alarm, trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    alarm.manual_trigger();
    let reads = [alarm.get_trigger(), alarm.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE],
        "two get_trigger() calls after manual_trigger() with TIMER stored");
    for pending in [3, 0x80, u8::MAX] {
        trigger.store(pending, ORDER);
        alarm.manual_trigger();
        let reads = [alarm.get_trigger(), alarm.get_trigger()];
        ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE],
            "two get_trigger() calls after manual_trigger() with {pending} stored");
    }
    ''',
    'repeated_calls_leave_one_pending_signal': r'''
    let (alarm, trigger) = alarm_with(0x40);
    alarm.manual_trigger();
    alarm.manual_trigger();
    alarm.manual_trigger();
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_SIGNAL, "stored value after three calls with 64 stored");
    let reads = [alarm.get_trigger(), alarm.get_trigger(), alarm.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
        "three get_trigger() calls after three manual_trigger() calls");
    ''',
    'signals_again_after_each_signal_is_read': r'''
    let (alarm, trigger) = alarm_with(0xc3);
    alarm.manual_trigger();
    let mut reads = ::std::vec::Vec::new();
    for _ in 0..4 {
        reads.push(alarm.get_trigger());
        reads.push(alarm.get_trigger());
        alarm.manual_trigger();
    }
    reads.push(trigger.load(ORDER));
    ::std::assert_eq!(reads, [2, 0, 2, 0, 2, 0, 2, 0, 2],
        "two get_trigger() calls after each of four manual_trigger() calls, starting with 195 stored, then the stored value");
    ''',
    'signal_is_seen_through_every_alarm_sharing_the_trigger': r'''
    let (first, trigger) = alarm_with(ALARM_TRIGGER_NONE);
    let second = sharing(&trigger);
    let third = sharing(&trigger);
    second.manual_trigger();
    let seen = [first.trigger.load(ORDER), second.trigger.load(ORDER), third.trigger.load(ORDER), trigger.load(ORDER)];
    ::std::assert_eq!(seen, [ALARM_TRIGGER_SIGNAL; 4], "every handle after manual_trigger() on the second alarm");
    let reads = [third.get_trigger(), first.get_trigger(), second.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE, ALARM_TRIGGER_NONE],
        "third, first and second alarms read in turn");
    trigger.store(ALARM_TRIGGER_TIMER, ORDER);
    third.manual_trigger();
    let reads = [first.get_trigger(), second.get_trigger()];
    ::std::assert_eq!(reads, [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_NONE],
        "first and second alarms after manual_trigger() on the third with TIMER stored");
    ''',
    'leaves_separate_triggers_unchanged': r'''
    let (alarm, trigger) = alarm_with(ALARM_TRIGGER_NONE);
    let (timer, timer_trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let (other, other_trigger) = alarm_with(0x77);
    alarm.manual_trigger();
    ::std::assert_eq!([trigger.load(ORDER), timer_trigger.load(ORDER), other_trigger.load(ORDER)],
        [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_TIMER, 0x77], "three triggers after manual_trigger() on the first alarm");
    other.manual_trigger();
    ::std::assert_eq!([trigger.load(ORDER), timer_trigger.load(ORDER), other_trigger.load(ORDER)],
        [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_TIMER, ALARM_TRIGGER_SIGNAL],
        "three triggers after manual_trigger() on the third alarm");
    ::std::assert_eq!(timer.get_trigger(), ALARM_TRIGGER_TIMER, "second alarm read");
    ''',
    'keeps_the_trigger_allocation_and_reference_counts': r'''
    let (alarm, trigger) = alarm_with(0x81);
    let watcher = ::std::sync::Arc::downgrade(&trigger);
    alarm.manual_trigger();
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_SIGNAL, "stored value after manual_trigger() with 129 stored");
    for _ in 0..1000 {
        alarm.manual_trigger();
    }
    ::std::assert_eq!(trigger.load(ORDER), ALARM_TRIGGER_SIGNAL, "stored value after the calls");
    ::std::assert!(::std::sync::Arc::ptr_eq(&alarm.trigger, &trigger), "alarm trigger allocation after the calls");
    ::std::assert_eq!(::std::sync::Arc::strong_count(&trigger), 2, "strong references after the calls");
    ::std::assert_eq!(::std::sync::Arc::weak_count(&trigger), 1, "weak references after the calls");
    ::std::mem::drop(alarm);
    ::std::assert_eq!(::std::sync::Arc::strong_count(&trigger), 1, "strong references after dropping the alarm");
    ::std::mem::drop(trigger);
    ::std::assert_eq!(watcher.strong_count(), 0, "strong references after dropping every handle");
    ::std::assert!(watcher.upgrade().is_none(), "trigger allocation after dropping every handle");
    ''',
    'matches_a_store_model_over_a_long_sequence': r'''
    let (first, trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    let second = sharing(&trigger);
    let (separate, separate_trigger) = alarm_with(ALARM_TRIGGER_TIMER);
    first.manual_trigger();
    ::std::assert_eq!((trigger.load(ORDER), separate_trigger.load(ORDER)), (ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_TIMER),
        "shared and separate triggers after manual_trigger() on the first alarm");
    let mut shared_model = ALARM_TRIGGER_SIGNAL;
    let mut separate_model = ALARM_TRIGGER_TIMER;
    let mut state = 0x2545_f491_4f6c_dd1d_u64;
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
                first.manual_trigger();
                shared_model = ALARM_TRIGGER_SIGNAL;
            }
            3 => {
                second.manual_trigger();
                shared_model = ALARM_TRIGGER_SIGNAL;
            }
            _ => {
                separate.manual_trigger();
                separate_model = ALARM_TRIGGER_SIGNAL;
            }
        }
        ::std::assert_eq!((trigger.load(ORDER), separate_trigger.load(ORDER)), (shared_model, separate_model),
            "step {step}: shared and separate triggers");
    }
    ''',
}
