"""Clearly fake policy PDFs for tests and evals. Needs the ``fpdf2`` extra."""

import random
from datetime import date, timedelta

_FIRST = ["Test", "Sample", "Demo", "Mock"]
_LAST = ["Person", "Holder", "Insured", "Customer"]
_PRODUCTS = ["Fake Health Plan", "Sample Care Cover", "Demo Family Shield", "Mock Secure Plus"]
_MONTHS = [
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
]  # fmt: skip


def _fmt_date(d: date, style: int) -> str:
    if style == 0:
        return f"{d.day:02d}/{d.month:02d}/{d.year}"
    if style == 1:
        return f"{d.day} {_MONTHS[d.month - 1]} {d.year}"
    if style == 2:
        return f"{d.day:02d}-{_MONTHS[d.month - 1][:3]}-{d.year}"
    return f"{d.year}-{d.month:02d}-{d.day:02d}"


def fake_policy_truth(seed: int) -> dict[str, str]:
    """Ground truth for ``fake_policy_pdf(seed)``, keyed by ``FIELD_NAMES``."""
    rng = random.Random(seed)  # noqa: S311 - fake data, not security
    start = date(2030, 1, 1) + timedelta(days=rng.randrange(0, 700))
    end = start + timedelta(days=364)
    style = rng.randrange(4)
    amount = rng.choice([300000, 500000, 750000, 1000000, 1500000])
    return {
        "policy_number": f"FAKE-{rng.randrange(1, 10000):04d}",
        "insured_name": f"{rng.choice(_FIRST)} {rng.choice(_LAST)}",
        "product_name": rng.choice(_PRODUCTS),
        "policy_start_date": _fmt_date(start, style),
        "policy_end_date": _fmt_date(end, style),
        "sum_insured": f"Rs. {amount:,}",
    }


def fake_policy_pdf(seed: int) -> bytes:
    """A one-to-three page text-layer PDF with fake content and headings for the segmenter."""
    from fpdf import FPDF  # imported lazily: only the testing helper needs it

    t = fake_policy_truth(seed)
    pages = 1 + seed % 3
    pdf = FPDF()
    pdf.set_auto_page_break(auto=False)

    def page(blocks: list[tuple[str, str]]) -> None:
        pdf.add_page()
        pdf.set_font("Helvetica", size=11)
        for kind, text in blocks:
            if kind == "h":
                pdf.set_font("Helvetica", style="B", size=13)
                pdf.multi_cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")
                pdf.set_font("Helvetica", size=11)
            else:
                pdf.multi_cell(0, 6, text, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)

    page(
        [
            ("h", "FAKE POLICY SCHEDULE"),
            ("p", "This is a fake document for software tests only."),
            ("p", f"Policy Number: {t['policy_number']}"),
            ("p", f"Insured Name: {t['insured_name']}"),
            ("p", f"Product: {t['product_name']}"),
            ("p", f"Policy Start Date: {t['policy_start_date']}"),
            ("p", f"Policy End Date: {t['policy_end_date']}"),
            ("p", f"Sum Insured: {t['sum_insured']}"),
            ("h", "1. Definitions"),
            ("p", "In this fake policy, Hospital means any invented place used in tests."),
        ]
    )
    if pages >= 2:
        page(
            [
                ("h", "2. Coverage"),
                ("p", "The fake plan covers invented in-patient costs up to the stated amount."),
                ("p", "(a) Room rent is covered in a fake single room."),
                ("p", "(b) Fake day-care procedures are covered."),
                ("h", "SECTION 4 EXCLUSIONS"),
                ("p", "Nothing real is covered. Test exclusions apply to all fake claims."),
            ]
        )
    if pages >= 3:
        page(
            [
                ("h", "5. Claims Procedure"),
                ("p", "Send the fake claim form to the test desk within 30 days."),
                ("h", "6. General Conditions"),
                ("p", "These conditions are invented. No real insurer or rule is described."),
            ]
        )
    return bytes(pdf.output())
