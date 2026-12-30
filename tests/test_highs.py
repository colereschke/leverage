"""The HiGHS adapter implements the binary solver contract."""

import highspy
import pytest


def test_highs_maximizes_binary_objective_with_bounded_sparse_rows() -> None:
    from leverage.solvers import BinaryProblem, BinaryVariable, LinearRow, Optimal
    from leverage.solvers.highs import HighsSolver

    problem = BinaryProblem(
        variables=(BinaryVariable(5), BinaryVariable(4), BinaryVariable(-3, lower=1)),
        rows=(LinearRow(((0, 2), (1, 3)), lower=1, upper=3),),
    )

    assert HighsSolver().solve(problem) == Optimal((0, 2))


def test_highs_proves_infeasibility_with_empty_required_row() -> None:
    from leverage.solvers import BinaryProblem, BinaryVariable, Infeasible, LinearRow
    from leverage.solvers.highs import HighsSolver

    result = HighsSolver().solve(
        BinaryProblem(variables=(BinaryVariable(1),), rows=(LinearRow((), lower=1),))
    )

    assert isinstance(result, Infeasible)


def test_highs_time_limit_preserves_reason_without_reading_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from leverage.solvers import BinaryProblem, BinaryVariable, Stopped
    from leverage.solvers.highs import HighsSolver

    def timed_out(self: highspy.Highs) -> highspy.HighsModelStatus:
        return highspy.HighsModelStatus.kTimeLimit

    def unexpected_solution(self: highspy.Highs) -> highspy.HighsSolution:
        pytest.fail("the adapter read unproven solution values")

    monkeypatch.setattr(highspy.Highs, "getModelStatus", timed_out)
    monkeypatch.setattr(highspy.Highs, "getSolution", unexpected_solution)

    result = HighsSolver().solve(BinaryProblem(variables=(BinaryVariable(1),), rows=()))

    assert isinstance(result, Stopped)
    assert "time limit" in result.reason.lower()


def test_highs_api_error_is_a_stop_with_context() -> None:
    from leverage.solvers import BinaryProblem, BinaryVariable, LinearRow, Stopped
    from leverage.solvers.highs import HighsSolver

    result = HighsSolver().solve(
        BinaryProblem(variables=(BinaryVariable(1),), rows=(LinearRow(((1, 1),), upper=1),))
    )

    assert isinstance(result, Stopped)
    assert "load" in result.reason.lower()
