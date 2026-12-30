"""Translate a sparse binary maximization problem to HiGHS."""

import highspy

from leverage.solvers import BinaryProblem, Infeasible, Optimal, SolveResult, Stopped


class HighsSolver:
    def solve(self, problem: BinaryProblem) -> SolveResult:
        # The public highspy wrapper leaves its zero-argument constructor untyped.
        highs = highspy.Highs()  # type: ignore[no-untyped-call]
        for name, value in (
            ("output_flag", False),
            ("threads", 1),
            ("mip_rel_gap", 0.0),
            ("mip_abs_gap", 0.0),
        ):
            if highs.setOptionValue(name, value) != highspy.HighsStatus.kOk:
                return Stopped(f"HiGHS could not set {name}")

        if highs.passModel(_to_lp(problem)) != highspy.HighsStatus.kOk:
            return Stopped("HiGHS could not load the binary problem")

        run_status = highs.run()
        status = highs.getModelStatus()
        reason = highs.modelStatusToString(status)
        if run_status == highspy.HighsStatus.kError:
            return Stopped(f"HiGHS run failed: {reason}")
        if status == highspy.HighsModelStatus.kInfeasible:
            return Infeasible(reason)
        if status != highspy.HighsModelStatus.kOptimal:
            return Stopped(reason)

        solution = highs.getSolution()
        if not solution.value_valid or len(solution.col_value) != len(problem.variables):
            return Stopped("HiGHS reported optimality without usable column values")
        return Optimal(
            tuple(index for index, value in enumerate(solution.col_value) if value > 0.5)
        )


def _to_lp(problem: BinaryProblem) -> highspy.HighsLp:
    lp = highspy.HighsLp()
    lp.sense_ = highspy.ObjSense.kMaximize
    lp.num_col_ = len(problem.variables)
    lp.num_row_ = len(problem.rows)
    lp.col_cost_ = [var.objective for var in problem.variables]
    lp.col_lower_ = [float(var.lower) for var in problem.variables]
    lp.col_upper_ = [float(var.upper) for var in problem.variables]
    lp.integrality_ = [highspy.HighsVarType.kInteger] * lp.num_col_
    lp.row_lower_ = [row.lower for row in problem.rows]
    lp.row_upper_ = [row.upper for row in problem.rows]

    starts = [0]
    columns: list[int] = []
    coefficients: list[float] = []
    for row in problem.rows:
        for column, coefficient in row.terms:
            columns.append(column)
            coefficients.append(coefficient)
        starts.append(len(columns))
    matrix = lp.a_matrix_
    matrix.format_ = highspy.MatrixFormat.kRowwise
    matrix.num_col_ = lp.num_col_
    matrix.num_row_ = lp.num_row_
    matrix.start_ = starts
    matrix.index_ = columns
    matrix.value_ = coefficients
    return lp
