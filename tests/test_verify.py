"""Answer verification: real figures must trace to tool outputs; labels and dates must be ignored."""
from verify import extract_numbers, feedback, verify

FACTS = [
    "[F1] BA revenue FY2022 = $66,608.0 million (raw value 66,608,000,000.0000 USD)",
    "[F3] BA gross_profit FY2022 = $3,502.0 million",
    "(3502 / 66608) * 100 = 5.25763",
    "(3017 / 62286) * 100 = 4.84379",
]
KEYS = [66608e6, 3502e6, 62286e6, 3017e6, 5.25763, 4.84379]


def texts(answer):
    return [n.text for n in extract_numbers(answer)]


def test_labels_dates_and_periods_are_not_numbers():
    answer = ("Per [F1] and [S3, S4], FY2022 Q2 results in the 10-K (Item 7, Note 12) filed "
              "January 27, 2023, Dec 31, 2022 and November 2021, period 2022-12-31. 3 segments.")
    assert texts(answer) == []


def test_units_and_rounding_match():
    answer = "Revenue was $66.6 billion ($66,608M), margin 5.26%, up from 4.84% [F1]."
    check = verify(answer, FACTS, KEYS)
    assert check.status == "verified", check.as_dict()


def test_mental_arithmetic_is_derived_not_verified():
    answer = "Margin rose from 4.84% to 5.26%, about 0.41 percentage points."
    check = verify(answer, FACTS, KEYS)
    assert check.status == "derived"
    assert check.derived == ["0.41 percentage points"]


def test_made_up_number_is_unsupported():
    answer = "Revenue was $66,608 million and the cloud margin was 71.3% [F1]."
    check = verify(answer, FACTS, KEYS)
    assert check.status == "unverified"
    assert check.unsupported == ["71.3%"]
    assert '"71.3%"' in feedback(check)


def test_negatives_and_ratios_parse():
    nums = {n.text: (n.value, n.kind) for n in extract_numbers("Net loss ($5,053) million; quick ratio 0.85x.")}
    assert nums["($5,053"] == (-5053.0, "money")
    assert nums["0.85x"] == (0.85, "ratio")


def test_model_names_are_not_ratios():
    assert texts("Deliveries of the 777X slipped.") == []


def test_qualitative_answer_has_nothing_to_check():
    assert verify("Boeing's business is cyclical [S1].", FACTS, KEYS).status == "no_numbers"
