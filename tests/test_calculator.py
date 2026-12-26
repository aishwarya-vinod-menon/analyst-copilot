"""The agent's calculator must do arithmetic correctly and refuse everything else."""
import pytest

from agent import safe_eval


@pytest.mark.parametrize("expr, expected", [
    ("(3502 / 66608) * 100", 5.257626),
    ("(281724 - 245122) / 245122 * 100", 14.932156),
    ("2 ** 10", 1024),
    ("-(5 - 8)", 3),
    ("$66,608 - $63,106", 3502),          # $ and thousands separators are tolerated
    ("10 % 3", 1),
])
def test_arithmetic(expr, expected):
    assert safe_eval(expr) == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize("expr", [
    "__import__('os').system('echo hacked')",   # code execution
    "open('/etc/passwd').read()",                # file access
    "(1).__class__",                             # attribute access
    "x + 1",                                     # names
    "[1, 2, 3]",                                 # anything that isn't a number
    "9 ** 9999",                                 # huge exponent (would hang the server)
])
def test_rejects_non_arithmetic(expr):
    with pytest.raises((ValueError, SyntaxError)):
        safe_eval(expr)


def test_division_by_zero_is_an_error_not_a_crash():
    with pytest.raises(ZeroDivisionError):
        safe_eval("1 / 0")
