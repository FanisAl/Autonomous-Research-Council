"""Verify first-return claims from the frozen equation and initial condition."""

from math import exp, isfinite


def pair(value):
    return [value.real, value.imag]


def point(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(component) in (float, int) and isfinite(component) for component in value))


def check_route(record, initial, damping, feedback_jump, *, numerical, roundoff):
    grid = record["grid"]
    step = damping / grid
    # Before the return, Heun on the homogeneous equation has one constant amplification factor.
    factor = 1 - step + step * step / 2 if numerical else exp(-step)
    expected_return = initial * factor ** grid
    errors = [abs(complex(*state) - initial * factor ** i) for i, state in enumerate(record["states"][:grid + 1])]
    initial_error = errors[0]
    left = -damping * expected_return
    expected_metadata = {"left_rhs": left, "right_rhs": left + feedback_jump}
    if numerical:
        expected_metadata.update(last_pre_return_stage_feedback=0j, first_post_return_stage_feedback=feedback_jump)
    else:
        expected_metadata["jump"] = feedback_jump
    boundary = record.get("boundary")
    valid = (isinstance(boundary, dict) and boundary.keys() == expected_metadata.keys()
             and all(map(point, boundary.values())))
    metadata_errors = ({key: abs(complex(*boundary[key]) - expected) for key, expected in expected_metadata.items()}
                       if valid else None)
    passed = (valid and initial_error == 0 and max(errors) <= roundoff
              and max(metadata_errors.values()) <= roundoff)
    return {"status": "PASS" if passed else "FAIL", "grid": grid,
            "initial_error": initial_error, "maximum_pre_return_error": max(errors), "first_return_state_error": errors[-1],
            "metadata_errors": metadata_errors}


def boundary_check(parameters, numerical, analytical, tolerance, *, earlier_grids=(), roundoff=1e-12):
    """Check both routes against the model and retain the original absolute tolerances."""
    initial = complex(*parameters["initial"])
    damping = parameters["alpha_T"]
    jump = -complex(*parameters["beta_T"]) * initial
    expected_state = initial * exp(-damping)
    expected_left = -damping * expected_state
    expected_right = expected_left + jump

    checked_analytical = check_route(analytical, initial, damping, jump, numerical=False, roundoff=roundoff)
    checked_numerical = {str(record["grid"]): check_route(record, initial, damping, jump, numerical=True, roundoff=roundoff)
                         for record in (*earlier_grids, numerical)}
    observed_state = complex(*numerical["states"][numerical["grid"]])
    continuity_error = abs(observed_state - expected_state)
    actual = numerical.get("boundary")
    left_feedback = right_feedback = rhs_errors = jump_error = None
    if checked_numerical[str(numerical["grid"])]["metadata_errors"] is not None:
        left_feedback = actual["last_pre_return_stage_feedback"]
        right_feedback = actual["first_post_return_stage_feedback"]
        left, right = complex(*actual["left_rhs"]), complex(*actual["right_rhs"])
        rhs_errors = {"left": abs(left - expected_left), "right": abs(right - expected_right)}
        jump_error = abs(right - left - jump)
    rhs_tolerance = abs(damping) * tolerance + roundoff
    passed = (checked_analytical["status"] == "PASS" and all(row["status"] == "PASS" for row in checked_numerical.values())
              and continuity_error <= tolerance and left_feedback == [0, 0] and jump_error <= roundoff
              and max(rhs_errors.values()) <= rhs_tolerance)
    return {"status": "PASS" if passed else "FAIL", "return_time_over_T": 1,
            "declared_model": {"initial": pair(initial), "state_at_return": pair(expected_state), "left_rhs": pair(expected_left),
                               "right_rhs": pair(expected_right), "jump": pair(jump)},
            "analytical": checked_analytical, "numerical_by_grid": checked_numerical,
            "continuity_error": continuity_error, "jump_error": jump_error, "one_sided_rhs_errors": rhs_errors,
            "left_stage_feedback": left_feedback, "right_stage_feedback": right_feedback}
