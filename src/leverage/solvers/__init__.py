"""Solver-independent contract for sparse binary maximization problems."""

from dataclasses import dataclass
from math import inf
from typing import Protocol


@dataclass(frozen=True, slots=True)
class BinaryVariable:
    objective: float
    lower: int = 0
    upper: int = 1


@dataclass(frozen=True, slots=True)
class LinearRow:
    terms: tuple[tuple[int, float], ...]  # column index and coefficient
    lower: float = -inf
    upper: float = inf


@dataclass(frozen=True, slots=True)
class BinaryProblem:
    variables: tuple[BinaryVariable, ...]
    rows: tuple[LinearRow, ...]


@dataclass(frozen=True, slots=True)
class Optimal:
    selected: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Infeasible:
    reason: str


@dataclass(frozen=True, slots=True)
class Stopped:
    reason: str


type SolveResult = Optimal | Infeasible | Stopped


class Solver(Protocol):
    def solve(self, problem: BinaryProblem) -> SolveResult:
        """Maximize the problem and return selections only with proof of optimality."""
        ...
