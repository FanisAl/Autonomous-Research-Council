"""A grid-history Heun solver for one delay and a finite time window."""


def pair(value):
    return [value.real, value.imag]


def feedback(history, delay_index, beta, active):
    return -beta * history[delay_index] if active else 0j


def solve(parameters, grid):
    alpha = parameters["alpha_T"]
    beta = complex(*parameters["beta_T"])
    past = [complex(*parameters["initial"])]
    step = 1 / grid
    boundary = {}
    for index in range(2 * grid):
        current = past[-1]
        active = index >= grid
        at_start = feedback(past, index - grid, beta, active)
        slope = -alpha * current + at_start
        probe = current + step * slope
        # A step ending at the discontinuity integrates up to its left limit.
        at_end = feedback(past, index + 1 - grid, beta, active)
        following = -alpha * probe + at_end
        past.append(current + step * (slope + following) / 2)
        if index == grid - 1:
            boundary["last_pre_return_stage_feedback"] = pair(at_end)
            boundary["left_rhs"] = pair(-alpha * past[-1] + at_end)
        elif index == grid:
            boundary["first_post_return_stage_feedback"] = pair(at_start)
            boundary["right_rhs"] = pair(slope)
    return {"states": [pair(value) for value in past], "boundary": boundary}
