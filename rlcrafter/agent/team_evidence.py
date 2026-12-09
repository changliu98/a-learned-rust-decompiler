"""Share a team's initial observation, without copying its whole-ELF graphs.

This is one in-process measurement delivered to the participants of the same
round. Inconclusive readings remain inconclusive; this is not the persistent
complete-check cache and cannot suppress a later explicit evaluation.
"""
from copy import deepcopy

from .check_receipt import key_of


_STATE = ('emission', 'spelled', 'evaluation', 'last_error', 'issues', '_issues_at',
          'last_draw', 'focus', 'round_candidate')


def shared_opening(tools):
    shared = getattr(tools, 'team_shared', None)
    if shared is None:
        return None
    sequence, program = tools.repository.effective_snapshot()
    tools.overlay.rebase(program)
    key = key_of(tools.measurement_components(program.revision))
    entry = shared.get('opening')
    if entry is None or entry['key'] != key:
        return None
    for name, value in entry['state'].items():
        setattr(tools, name, value)
    tools.function_runs = dict(entry['runs'])
    tools.measurement_changes = deepcopy(entry['changes'])
    if tools.examples is not None:
        tools.examples.record_check(program.revision, sequence)
    receipt = dict(track=entry['track'], revision=program.revision,
                   measured_at_staged_rules=entry['sequence'], key=key)
    tools.measurement_reuse = dict(served=True, shared_team=True, **receipt)
    outcome = deepcopy(entry['outcome'])
    if tools.examples is not None:
        outcome['example'] = tools._opening_example((outcome.get('example') or {}).get('verdict'))
    outcome.update(shared_team_measurement=receipt, served_note=(
        'This team shares one opening measurement of the identical full input, '
        'published revision and evaluation policy. The retained graphs are shared; '
        'no additional evaluation ran for this conversation. Inconclusive results '
        'remain inconclusive and may be explicitly reevaluated.'))
    return outcome


def keep_shared_opening(tools, outcome):
    # The workspace owns sharing and drops its receipt after the last peer.
    # This older in-process cache would deep-copy that entire report again
    # and keep it alive for the batch, after every peer has received it.
    if getattr(tools, 'workspace', None) is not None:
        return
    shared = getattr(tools, 'team_shared', None)
    if shared is None or not outcome.get('ok') or 'shared_team_measurement' in outcome:
        return
    revision = outcome.get('revision')
    if revision != tools.overlay.program.revision:
        return
    shared['opening'] = dict(
        key=key_of(tools.measurement_components(revision)),
        track=tools.track, sequence=outcome.get('staged_rules'),
        outcome=deepcopy(outcome), state={name: getattr(tools, name) for name in _STATE},
        runs=dict(tools.function_runs), changes=deepcopy(tools.measurement_changes),
    )
