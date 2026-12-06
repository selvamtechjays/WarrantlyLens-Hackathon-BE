"""The per-role eval set (evals/datasets/roles_v1.json) must pass in oracle mode: every role's tools answer from the
records and every gate holds (part checks, no save without a yes or Submit, supplier isolation)."""

import pytest

from evals.role_eval import check, load, run_case_oracle

pytestmark = pytest.mark.asyncio
CASES, FRAGMENTS = load()


def test_every_role_has_cases():
    assert {c["role"] for c in CASES} == {"showroom", "mechanic", "manufacturer", "supplier"}
    assert len({c["id"] for c in CASES}) == len(CASES)


def test_expectation_operators():
    r = {"models": [{"model": "A"}, {"model": "B"}], "n": 3, "s": "Hello"}
    assert check(r, {"models[*].model": {"has_all": ["A", "B"]}, "n": {"min": 2}, "s": {"contains": "hell"}, "x": {"absent": True}}) == []
    assert check(r, {"models[0].model": "B"})


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_role_case_oracle(case):
    row = await run_case_oracle(case, FRAGMENTS)
    assert row["passed"], row["failures"]
