"""Conditional method of steps through the second return endpoint."""

from math import exp

from .delayed_checks import boundary_check


def solve(parameters, grid):
    alpha = parameters["alpha_T"]
    beta = complex(*parameters["beta_T"])
    initial = complex(*parameters["initial"])
    values = []
    for index in range(2 * grid + 1):
        time = index / grid
        amplitude = initial * exp(-alpha * time)
        if index > grid:
            elapsed = time - 1
            amplitude -= initial * beta * elapsed * exp(-alpha * elapsed)
        values.append([amplitude.real, amplitude.imag])
    at_return = initial * exp(-alpha)
    left = -alpha * at_return
    jump = -beta * initial
    right = left + jump
    return {"states": values, "boundary": {"left_rhs": [left.real, left.imag],
                                          "right_rhs": [right.real, right.imag],
                                          "jump": [jump.real, jump.imag]}}
