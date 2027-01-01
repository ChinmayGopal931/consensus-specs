from eth_consensus_specs.test.context import (
    get_copy_of_spec,
    spec_test,
    with_config_overrides,
    with_matching_spec_config,
    with_phases,
    with_state,
)
from eth_consensus_specs.test.helpers.attestations import get_valid_attestations_at_slot
from eth_consensus_specs.test.helpers.block import build_empty_block
from eth_consensus_specs.test.helpers.constants import HEZE, IZAR
from eth_consensus_specs.test.helpers.fork_choice import (
    add_attestations,
    add_block,
    check_head_against_root,
    get_genesis_forkchoice_store_and_block,
    output_head_check,
    tick_and_add_block,
    tick_store_to_slot,
)
from eth_consensus_specs.test.helpers.izar.fork import enable_cross_fork_dispatch
from eth_consensus_specs.test.helpers.izar.registrations import register_xmss_pubkeys
from eth_consensus_specs.test.helpers.state import state_transition_and_sign_block

FORK_EPOCH = 2


def register_half(spec, state, slot, registered_members):
    """
    Register half of the validators. Of the committees of ``slot``,
    ``registered_members`` members register. Return these and the members that
    do not.
    """
    epoch = spec.compute_epoch_at_slot(slot)
    members = []
    for index in range(spec.get_committee_count_per_slot(state, epoch)):
        members += spec.get_beacon_committee(state, slot, spec.CommitteeIndex(index))
    registered, unregistered = members[:registered_members], members[registered_members:]
    others = [index for index in range(len(state.validators)) if index not in members]
    half = len(state.validators) // 2
    register_xmss_pubkeys(spec, state, registered + others[: half - len(registered)])
    return registered, unregistered


def run_boost_at_upgrade(spec, phases, state, core_votes, boost_wins):
    """
    Cross the upgrade while the justified checkpoint is still before it.

    Two blocks compete near the end of Heze. ``core_votes`` registered
    validators vote for the one that loses the tie-break, and more unregistered
    ones for the other, which is the head until the upgrade. From the first slot
    of Izar on, only the votes of the core count, so the head changes.

    The first Izar block then builds on the old head. It becomes the head if its
    proposer boost outweighs the votes of the core.
    """
    yield "post_fork", "meta", IZAR
    post_spec = get_copy_of_spec(phases[IZAR])
    enable_cross_fork_dispatch(spec, post_spec)
    fork_slot = spec.compute_start_slot_at_epoch(FORK_EPOCH)
    # The votes of the last Heze slot could only be applied in Izar
    slot = spec.Slot(fork_slot - 2)
    registered, unregistered = register_half(spec, state, slot, registered_members=core_votes)
    assert len(unregistered) > len(registered)

    test_steps = []
    heze_store, anchor_block = get_genesis_forkchoice_store_and_block(spec, state)
    fields = {name: getattr(heze_store, name) for name in heze_store.__dataclass_fields__}
    store = post_spec.Store(**fields)
    yield "anchor_state", state
    yield "anchor_block", anchor_block

    # Two blocks, added after their slot, so neither gets the proposer boost
    tick_store_to_slot(spec, store, slot + 1, test_steps)
    siblings = []
    for graffiti in (b"\x00" * 32, b"\x42" * 32):
        block_state = state.copy()
        block = build_empty_block(spec, block_state, slot=slot)
        block.body.graffiti = graffiti
        signed_block = state_transition_and_sign_block(spec, block_state, block)
        siblings.append((signed_block.message.hash_tree_root(), block_state))
        yield from add_block(spec, store, signed_block, test_steps)
    (core_root, core_state), (other_root, other_state) = sorted(
        siblings, key=lambda sibling: sibling[0]
    )

    for voters, voted_state in ((registered, core_state), (unregistered, other_state)):
        attestations = get_valid_attestations_at_slot(
            voted_state,
            spec,
            slot,
            participation_fn=lambda _slot, _index, committee, voters=voters: (
                committee & set(voters)
            ),
        )
        yield from add_attestations(spec, store, attestations, test_steps)
    check_head_against_root(spec, store, other_root)
    output_head_check(spec, store, test_steps)

    tick_store_to_slot(post_spec, store, fork_slot, test_steps)
    assert store.justified_checkpoint.epoch < FORK_EPOCH
    check_head_against_root(post_spec, store, core_root)

    # Half of the stake is in the core, so the boost is half of the boost in Heze.
    # It outweighs one vote but not two, and the boost in Heze outweighs both.
    vote = state.validators[registered[0]].effective_balance
    boost = post_spec.get_proposer_score(store)
    assert vote < boost < 2 * vote < spec.get_proposer_score(store)

    block = build_empty_block(post_spec, other_state, slot=fork_slot)
    signed_block = state_transition_and_sign_block(post_spec, other_state, block)
    boosted_root = signed_block.message.hash_tree_root()
    yield from tick_and_add_block(post_spec, store, signed_block, test_steps)
    assert store.proposer_boost_root == boosted_root
    check_head_against_root(post_spec, store, boosted_root if boost_wins else core_root)

    yield "steps", test_steps


@with_phases(phases=[HEZE], other_phases=[IZAR])
@spec_test
@with_config_overrides({"IZAR_FORK_EPOCH": FORK_EPOCH})
@with_state
@with_matching_spec_config(emitted_fork=IZAR)
def test_upgrade_proposer_boost_above_one_core_vote(spec, phases, state):
    """
    The boost of the first Izar block outweighs one vote of the core.
    """
    yield from run_boost_at_upgrade(spec, phases, state, core_votes=1, boost_wins=True)


@with_phases(phases=[HEZE], other_phases=[IZAR])
@spec_test
@with_config_overrides({"IZAR_FORK_EPOCH": FORK_EPOCH})
@with_state
@with_matching_spec_config(emitted_fork=IZAR)
def test_upgrade_proposer_boost_below_two_core_votes(spec, phases, state):
    """
    The boost of the first Izar block does not outweigh two votes of the core.
    As a fraction of the stake active in Heze, it would.
    """
    yield from run_boost_at_upgrade(spec, phases, state, core_votes=2, boost_wins=False)
