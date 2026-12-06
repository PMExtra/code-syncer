import pytest

from code_syncer.core.refs import PatternError, RefPattern, is_valid_ref_name
from code_syncer.core.rules import literal_collisions, make_rule, mirror_rules


@pytest.mark.parametrize(
    "name,ok",
    [
        ("refs/heads/main", True),
        ("refs/heads/feature/a-b_c", True),
        ("refs/heads/a..b", False),
        ("refs/heads/a b", False),
        ("refs/heads/.hidden", False),
        ("refs/heads/x.lock", False),
        ("refs/heads/x/", False),
        ("refs/heads//x", False),
        ("refs/heads/a@{b", False),
        ("refs/heads/a~1", False),
        ("heads/main", False),
    ],
)
def test_req_rule_02_ref_name_validation(name: str, ok: bool) -> None:
    assert is_valid_ref_name(name) is ok


def test_req_rule_02_wildcard_matches_slashes() -> None:
    p = RefPattern("refs/heads/release/*")
    assert p.match("refs/heads/release/1.0/hotfix") == "1.0/hotfix"
    assert p.match("refs/heads/main") is None
    assert RefPattern("refs/heads/*-stable").match("refs/heads/v1-stable") == "v1"


def test_req_rule_02_at_most_one_wildcard() -> None:
    with pytest.raises(PatternError):
        RefPattern("refs/heads/*/x/*")
    with pytest.raises(PatternError):
        make_rule("r", "refs/heads/*", "refs/heads/main")


def test_req_rule_02_mapping_and_reverse() -> None:
    rule = make_rule(
        "r",
        "refs/heads/release/*",
        "refs/heads/upstream/release/*",
        excludes=["refs/heads/release/tmp-*"],
    )
    assert rule.map_source("refs/heads/release/1.0") == "refs/heads/upstream/release/1.0"
    assert rule.map_source("refs/heads/release/tmp-x") is None
    assert rule.reverse("refs/heads/upstream/release/2.0") == "refs/heads/release/2.0"
    assert make_rule("r", "refs/heads/main").target.text == "refs/heads/main"


def test_req_rule_02_static_literal_collision() -> None:
    a = make_rule("a", "refs/heads/a", "refs/heads/x")
    b = make_rule("b", "refs/heads/b", "refs/heads/x", targets=["t2"])
    c = make_rule("c", "refs/heads/c", "refs/heads/y")
    assert literal_collisions([a, b, c]) == [(a, b)]
    d = make_rule("d", "refs/heads/d", "refs/heads/z", targets=["t1"])
    e = make_rule("e", "refs/heads/e", "refs/heads/z", targets=["t2"])
    assert literal_collisions([d, e]) == []


def test_req_rule_01_mirror_preset() -> None:
    rules = mirror_rules()
    assert [r.key for r in rules] == ["mirror:refs/heads/", "mirror:refs/tags/"]
    assert all(r.prune and r.non_ff == "force" for r in rules)


def test_mirror_namespaces_are_validated() -> None:
    """Design §7.4: refs/ prefix, trailing slash, no '*', no overlap."""
    assert [r.key for r in mirror_rules(["refs/heads/", "refs/notes/"])] == [
        "mirror:refs/heads/",
        "mirror:refs/notes/",
    ]
    for bad in (
        ["heads/"],
        ["refs/"],
        ["refs//"],
        ["refs/heads//"],
        ["refs/heads"],
        ["refs/heads/*/"],
        ["refs/heads/", "refs/heads/"],
        ["refs/heads/", "refs/heads/release/"],
        ["refs/heads/release/", "refs/heads/"],
    ):
        with pytest.raises(PatternError):
            mirror_rules(bad)
