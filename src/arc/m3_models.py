"""Deterministic science checkers for the authorized development fixtures."""

from fractions import Fraction
import re

from .common import ArcError


def rational(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,8}(?:/\d{1,8})?", value):
        raise ArcError("INVALID_QUANTITY", "Use a bounded rational quantity")
    try:
        return Fraction(value)
    except ZeroDivisionError as error:
        raise ArcError("INVALID_QUANTITY", "A quantity has a zero denominator") from error


def equation(source, locator, fields):
    if source is None:
        return None
    entries = source["locators"]
    record = entries.get(locator)
    if not isinstance(record, dict) or set(record) != set(fields):
        raise ArcError("INVALID_EQUATION", "The frozen equation does not match the checker contract")
    return record


class Delay:
    """x'=-k*x(t-T), zero prehistory, on the first two intervals. x is complex."""

    locator = "equation:delay"
    units = {"time": "s", "rate": "s^-1", "amplitude": "1", "intensity": "1"}

    def missing_prerequisites(self, source):
        data = equation(source, self.locator, ("delay", "rate", "sample", "history", "phase"))
        if data is None:
            return [{"kind": "SOURCE", "prerequisite": "SOURCE_REVISION", "locator": None}]
        if data["history"] is None:
            return [{"kind": "ASSUMPTION", "prerequisite": "INITIAL_HISTORY", "locator": self.locator}]
        return []

    def problem(self, source):
        data = equation(source, self.locator, ("delay", "rate", "sample", "history", "phase"))
        if data is None or data["history"] is None:
            return None
        delay, rate, sample = (rational(data[field]) for field in ("delay", "rate", "sample"))
        phase = {"real": (Fraction(1), Fraction(0)), "imaginary": (Fraction(0), Fraction(1))}.get(data["phase"])
        if not (data["history"] == "zero" and phase and 0 < delay and 0 < rate * delay <= 1
                and delay < sample < 2 * delay):
            raise ArcError("OUTSIDE_MODEL_DOMAIN", "The source lies outside the causal two-interval fixture")
        return delay, rate, sample, phase

    def expected(self, source):
        problem = self.problem(source)
        if problem is None:
            return None
        delay, rate, sample, _phase = problem
        # Integrate the constant delayed value on the first return interval.
        amplitude = 1 - rate * (sample - delay)
        return {"pre_intensity": Fraction(1), "boundary_intensity": Fraction(1), "post_intensity": amplitude ** 2}

    def verify(self, source, witness, measurements, tolerance):
        delay, rate, sample, phase = self.problem(source)
        values = witness.get("values")
        if set(witness) != {"form", "values"} or not isinstance(values, list) or len(values) != 4:
            return False
        a_real, a_imag, b_real, b_imag = map(rational, values)
        start = (a_real, a_imag)
        if witness["form"] == "coefficients":
            slope = (b_real, b_imag)
        elif witness["form"] == "endpoints":
            slope = ((b_real - a_real) / delay, (b_imag - a_imag) / delay)
        else:
            return False
        # On the first interval the verified initial value is constant. On the
        # next interval, continuity and the differential residual fix the line.
        if start != phase or any(s + rate * x != 0 for s, x in zip(slope, phase)):
            return False
        predicted = {"pre_intensity": sum(x*x for x in phase), "boundary_intensity": sum(x*x for x in start),
                     "post_intensity": sum((x + s*(sample-delay))**2 for x, s in zip(start, slope))}
        return measured(predicted, measurements, tolerance)


class Affine:
    """A different source format and obligation: position under constant velocity."""

    locator = "table:initial-data"
    units = {"time": "s", "position": "m", "velocity": "m/s"}

    def missing_prerequisites(self, source):
        data = equation(source, self.locator, ("position_m", "velocity_m_per_s", "sample_s"))
        if data is None:
            return [{"kind": "SOURCE", "prerequisite": "SOURCE_REVISION", "locator": None}]
        if data["position_m"] is None:
            return [{"kind": "ASSUMPTION", "prerequisite": "INITIAL_POSITION", "locator": self.locator}]
        return []

    def problem(self, source):
        data = equation(source, self.locator, ("position_m", "velocity_m_per_s", "sample_s"))
        if data is None or data["position_m"] is None:
            return None
        position, velocity, sample = (rational(data[field]) for field in ("position_m", "velocity_m_per_s", "sample_s"))
        if sample <= 0:
            raise ArcError("OUTSIDE_MODEL_DOMAIN", "Sample time must follow the initial value")
        return position, velocity, sample

    def expected(self, source):
        problem = self.problem(source)
        if problem is None:
            return None
        position, velocity, sample = problem
        return {"position": position + velocity * sample}

    def verify(self, source, witness, measurements, tolerance):
        position, velocity, sample = self.problem(source)
        values = witness.get("values")
        if set(witness) != {"form", "values"} or not isinstance(values, list) or len(values) != 2:
            return False
        start, end = map(rational, values)
        if witness["form"] == "endpoints":
            end = (end - start) / sample
        elif witness["form"] != "coefficients":
            return False
        return (start == position and end == velocity
                and measured({"position": start + end*sample}, measurements, tolerance))


def measured(expected, supplied, tolerance):
    return (set(expected) == set(supplied)
            and all(abs(rational(supplied[name]) - value) <= tolerance for name, value in expected.items()))


CHECKERS = {"delay-first-return-v1": Delay(), "affine-position-v1": Affine()}
