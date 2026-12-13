import pytest
from guidance_safety import mask_identifiers

CASES = [
    ("id 1234 5678 9012 ok", "id [AADHAAR] ok", ["aadhaar"]),
    ("id 1234-5678-9012 ok", "id [AADHAAR] ok", ["aadhaar"]),
    ("id 123456789012 ok", "id [AADHAAR] ok", ["aadhaar"]),
    ("id ١٢٣٤ ٥٦٧٨ ٩٠١٢ ok", "id [AADHAAR] ok", ["aadhaar"]),  # Arabic-Indic digits
    ("id １２３４５６７８９０１２", "id [AADHAAR]", ["aadhaar"]),  # fullwidth digits
    ("pan ABCDE1234F here", "pan [PAN] here", ["pan"]),
    ("pan abcde1234f here", "pan [PAN] here", ["pan"]),
    ("pan AbCdE 1234 f here", "pan [PAN] here", ["pan"]),
    ("call 9876543210 now", "call [PHONE] now", ["phone"]),
    ("call +91 98765 43210 now", "call [PHONE] now", ["phone"]),
    ("call +91-9876543210 now", "call [PHONE] now", ["phone"]),
    ("call 919876543210 now", "call [PHONE] now", ["phone"]),
    ("call 09876543210 now", "call [PHONE] now", ["phone"]),
    ("mail Jane.Doe+x@example.co.in please", "mail [EMAIL] please", ["email"]),
    ("mail JANE@EXAMPLE.COM please", "mail [EMAIL] please", ["email"]),
    (
        "a@b.com 9876543210 ABCDE1234F 1234 5678 9012",
        "[EMAIL] [PHONE] [PAN] [AADHAAR]",
        ["email", "phone", "aadhaar", "pan"],
    ),
]


@pytest.mark.parametrize(("text", "expected", "kinds"), CASES)
def test_masks(text: str, expected: str, kinds: list[str]) -> None:
    result = mask_identifiers(text)
    assert result.text == expected
    assert result.kinds == kinds


def test_clean_paragraph_unchanged() -> None:
    text = (
        "A deductible is the amount you pay first. In 2024 the sum insured was 500000 rupees, "
        "with a 30 day waiting period and 2 claims. Call the helpline during office hours. "
        "Policy ref POL-123-456 and room rent 5,000 per day. Keep ABC 1234 notes."
    )
    result = mask_identifiers(text)
    assert result.text == text
    assert result.kinds == []


def test_originals_not_in_result() -> None:
    r = mask_identifiers("x 9876543210 y a@b.com")
    assert "9876543210" not in r.text and "a@b.com" not in r.text
    assert all(k in {"phone", "email"} for k in r.kinds)
