from code_syncer.core.errors import ErrorCode
from code_syncer.core.plan import (
    Action,
    ItemStatus,
    PlanItem,
    apply_fast_forward,
    compute_plan,
    source_candidates,
)
from code_syncer.core.rules import make_rule

A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


def by_target(items: list[PlanItem], remote: str = "t1") -> dict[str, PlanItem]:
    return {i.target_ref: i for i in items if i.target_remote_id == remote}


def test_req_aud_02_actions_create_update_noop() -> None:
    rule = make_rule("r1", "refs/heads/*")
    items = compute_plan(
        [rule],
        {"refs/heads/a": A, "refs/heads/b": B, "refs/heads/c": C},
        {"t1": {"refs/heads/b": B, "refs/heads/c": D}},
    )
    got = by_target(items)
    assert got["refs/heads/a"].action is Action.CREATE
    assert got["refs/heads/b"].action is Action.NOOP
    assert got["refs/heads/b"].status is ItemStatus.SUCCESS
    assert got["refs/heads/c"].action is Action.UPDATE
    assert all(i.rule_key == "r1" for i in items)


def test_req_rule_02_rule_targets_and_multiple_rules() -> None:
    r1 = make_rule("r1", "refs/heads/main", targets=["t1"])
    r2 = make_rule("r2", "refs/heads/main", "refs/heads/upstream/main")
    items = compute_plan([r1, r2], {"refs/heads/main": A}, {"t1": {}, "t2": {}})
    assert sorted((i.target_remote_id, i.target_ref, i.rule_key) for i in items) == [
        ("t1", "refs/heads/main", "r1"),
        ("t1", "refs/heads/upstream/main", "r2"),
        ("t2", "refs/heads/upstream/main", "r2"),
    ]


def test_req_rule_02_collision_fails_all_sources() -> None:
    r1 = make_rule("r1", "refs/heads/a/*", "refs/heads/x/*")
    r2 = make_rule("r2", "refs/heads/b/*", "refs/heads/x/*")
    items = compute_plan(
        [r1, r2], {"refs/heads/a/1": A, "refs/heads/b/1": B, "refs/heads/a/2": C}, {"t1": {}}
    )
    collided = [i for i in items if i.target_ref == "refs/heads/x/1"]
    assert {i.source_ref for i in collided} == {"refs/heads/a/1", "refs/heads/b/1"}
    assert all(i.reason_code is ErrorCode.REF_COLLISION for i in collided)
    assert by_target(items)["refs/heads/x/2"].status is ItemStatus.PENDING


def test_req_rule_02_invalid_mapped_name_fails() -> None:
    rule = make_rule("r", "refs/heads/*x", "refs/heads/*lock")
    items = compute_plan([rule], {"refs/heads/a.x": A}, {"t1": {}})
    assert items[0].target_ref == "refs/heads/a.lock"
    assert items[0].reason_code is ErrorCode.INVALID_REF_NAME


def test_req_rule_04_prune_respects_other_rules_and_excludes() -> None:
    r1 = make_rule("r1", "refs/heads/*", excludes=["refs/heads/keep-*"], prune=True)
    r2 = make_rule("r2", "refs/tags/v1", "refs/heads/from-tag")
    items = compute_plan(
        [r1, r2],
        {"refs/heads/main": A, "refs/tags/v1": B},
        {
            "t1": {
                "refs/heads/main": A,
                "refs/heads/gone": C,  # deleted
                "refs/heads/keep-me": C,  # excluded: kept
                "refs/heads/from-tag": D,  # produced by r2: kept
            }
        },
    )
    deletes = [i for i in items if i.action is Action.DELETE]
    assert [(i.target_ref, i.source_ref, i.rule_key) for i in deletes] == [
        ("refs/heads/gone", "refs/heads/gone", "r1")
    ]
    assert by_target(items)["refs/heads/from-tag"].action is Action.UPDATE


def test_req_rule_04_prune_off_by_default() -> None:
    items = compute_plan([make_rule("r", "refs/heads/*")], {}, {"t1": {"refs/heads/x": A}})
    assert items == []


def test_req_trg_01_scoped_run_only_touches_scope() -> None:
    rule = make_rule("r", "refs/heads/*", prune=True)
    source = {"refs/heads/a": A, "refs/heads/b": B}
    target = {"t1": {"refs/heads/gone": C, "refs/heads/old": D}}
    items = compute_plan([rule], source, target, scope=["refs/heads/a", "refs/heads/gone"])
    assert sorted(i.target_ref for i in items) == ["refs/heads/a", "refs/heads/gone"]
    assert source_candidates([rule], source, ["refs/heads/a"]) == ["refs/heads/a"]


def test_req_trg_01_scoped_prune_does_not_delete_ref_produced_out_of_scope() -> None:
    r1 = make_rule("r1", "refs/heads/*", prune=True)
    r2 = make_rule("r2", "refs/tags/v1", "refs/heads/v1")
    items = compute_plan(
        [r1, r2], {"refs/tags/v1": A}, {"t1": {"refs/heads/v1": A}}, scope=["refs/heads/v1"]
    )
    assert items == []


def test_req_rule_03_non_ff_policies() -> None:
    def item(non_ff: str, ref: str = "refs/heads/x") -> PlanItem:
        rule = make_rule("r", "refs/*", non_ff=non_ff)
        return compute_plan([rule], {ref: A}, {"t1": {ref: B}})[0]

    rejected = item("reject")
    apply_fast_forward(rejected, False)
    assert rejected.reason_code is ErrorCode.NON_FAST_FORWARD
    forced = item("force")
    apply_fast_forward(forced, False)
    assert forced.action is Action.FORCE_UPDATE and forced.status is ItemStatus.PENDING
    skipped = item("skip")
    apply_fast_forward(skipped, False)
    assert skipped.status is ItemStatus.SKIPPED
    ff = item("reject")
    apply_fast_forward(ff, True)
    assert ff.action is Action.UPDATE and ff.status is ItemStatus.PENDING
    tag = item("reject", "refs/tags/v1")
    apply_fast_forward(tag, True)
    assert tag.reason_code is ErrorCode.NON_FAST_FORWARD
