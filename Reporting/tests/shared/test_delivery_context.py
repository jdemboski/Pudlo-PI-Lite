import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'shared', 'scripts'))

from delivery_context import _derive_active_stage


def test_derive_active_stage_uat_dominant():
    dist = {"backlog": 5, "in_progress": 3, "sit": 2, "uat": 20, "done": 10}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_sit_when_no_uat():
    dist = {"backlog": 5, "in_progress": 3, "sit": 15, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "sit"


def test_derive_active_stage_in_progress():
    dist = {"backlog": 3, "in_progress": 12, "sit": 0, "uat": 0, "done": 10}
    assert _derive_active_stage(dist) == "in_progress"


def test_derive_active_stage_planning():
    dist = {"backlog": 20, "in_progress": 2, "sit": 0, "uat": 0, "done": 5}
    assert _derive_active_stage(dist) == "planning"


def test_derive_active_stage_closing():
    dist = {"backlog": 0, "in_progress": 0, "sit": 0, "uat": 0, "done": 50}
    assert _derive_active_stage(dist) == "closing"


def test_derive_active_stage_empty():
    assert _derive_active_stage({}) == "closing"


def test_derive_active_stage_uat_threshold_exactly_10pct():
    # 10 UAT out of 100 remaining = exactly 10% → should be "uat"
    dist = {"backlog": 40, "in_progress": 40, "sit": 10, "uat": 10, "done": 0}
    assert _derive_active_stage(dist) == "uat"


def test_derive_active_stage_uat_below_threshold():
    # 5 UAT out of 100 remaining = 5% → not uat, check sit
    dist = {"backlog": 40, "in_progress": 40, "sit": 15, "uat": 5, "done": 0}
    assert _derive_active_stage(dist) == "sit"
