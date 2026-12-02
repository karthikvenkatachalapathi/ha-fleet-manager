"""Bulk updates dispatch one home's items in a safe order: everything ordinary first, then Supervisor, then Core, then OS last.
Reason: Supervisor/Core/OS updates restart the platform that carries every other update, so they must not run while others are in flight."""
import pytest
from test_bulk_repair import lab  # noqa: F401  (fixture)

from fleet_manager.models import UpdateRecord
from fleet_manager.services import bulk
from fleet_manager.services.bulk import dispatch_rank


@pytest.mark.parametrize('category,rank', [('Add-on', 0), ('HACS', 0), ('Update Entity', 0), ('Firmware', 0), ('Supervisor', 1), ('Core', 2), ('OS', 3), (None, 0)])
def test_rank_by_category(category, rank):
    assert dispatch_rank(category) == rank


def _seed_mixed(lab, order):  # noqa: F811
    """One home; categories created in the caller's (deliberately unsafe) selection order."""
    ids = lab.seed((len(order),))
    with lab.factory() as db:
        for uid, cat in zip(ids, order):
            db.get(UpdateRecord, uid).category = cat
        db.commit()
    return ids


def _drain(lab, job_id, passes=12):  # noqa: F811
    order = []
    for _ in range(passes):
        before = len(lab.posts)
        bulk.run_cycle(lab.factory)
        order += [lab.posts[i][1]['entity_id'] for i in range(before, len(lab.posts))]
        lab.finish()
    return order


def test_core_selected_first_is_still_sent_after_the_ordinary_updates(lab):  # noqa: F811
    ids = _seed_mixed(lab, ['Core', 'Add-on', 'Add-on'])
    r = lab.queue(ids)
    sent = _drain(lab, r['job_id'])
    assert sent == ['update.h0_1', 'update.h0_2', 'update.h0_0'], sent


def test_supervisor_then_core_then_os_regardless_of_selection_order(lab):  # noqa: F811
    ids = _seed_mixed(lab, ['OS', 'Core', 'Add-on', 'Supervisor', 'HACS'])
    r = lab.queue(ids)
    sent = _drain(lab, r['job_id'])
    assert sent == ['update.h0_2', 'update.h0_4', 'update.h0_3', 'update.h0_1', 'update.h0_0'], sent


def test_nothing_else_for_that_home_is_sent_while_core_is_in_flight(lab):  # noqa: F811
    ids = _seed_mixed(lab, ['Core', 'Add-on'])
    r = lab.queue(ids)
    bulk.run_cycle(lab.factory)            # add-on goes first
    lab.finish(); bulk.run_cycle(lab.factory)  # now Core is dispatched and stays in progress
    posted = [p[1]['entity_id'] for p in lab.posts]
    assert posted == ['update.h0_1', 'update.h0_0']
    for _ in range(3):
        bulk.run_cycle(lab.factory)
    assert [p[1]['entity_id'] for p in lab.posts] == posted


def test_ordering_is_per_home_so_other_homes_are_not_held_back_by_a_core_update(lab):  # noqa: F811
    ids = lab.seed((2, 1))
    with lab.factory() as db:
        db.get(UpdateRecord, ids[0]).category = 'Core'
        db.commit()
    r = lab.queue(ids)
    bulk.run_cycle(lab.factory)
    first = sorted(p[1]['entity_id'] for p in lab.posts)
    assert first == ['update.h0_1', 'update.h1_0'], first


def test_equal_ranks_keep_the_selection_order(lab):  # noqa: F811
    ids = _seed_mixed(lab, ['Add-on', 'HACS', 'Update Entity'])
    r = lab.queue(ids)
    assert _drain(lab, r['job_id']) == ['update.h0_0', 'update.h0_1', 'update.h0_2']


def test_the_stored_job_lists_results_in_the_order_they_will_run(lab):  # noqa: F811
    ids = _seed_mixed(lab, ['Core', 'Add-on'])
    r = lab.queue(ids)
    assert [x['update'] for x in r['results']] == [ids[1], ids[0]]
