from pathlib import Path

import filing_prompt
from filing_prompt import FilingPlan, build_filing_prompt, write_filing_prompt


def plan(**overrides):
    values = dict(
        pin_dash="99-01-001-001-0000", address="1 TEST ST, CHICAGO", year="2026",
        current_market_value=400000.0, desired_market_value=350000,
        reasons=[("Lack of Uniformity/Comparables", "Similar homes assessed lower per sqft")],
        property_use="Single Family",
        attachments=[("Appeal Narrative", Path("out/n.pdf"))],
    )
    values.update(overrides)
    return FilingPlan(**values)


def test_prompt_keeps_a_person_in_charge():
    text = build_filing_prompt(plan())
    assert "I log in myself" in text
    assert "Never click the final Submit" in text
    assert "Stop and ask" in text


def test_prompt_carries_the_values_and_year_specific_url():
    text = build_filing_prompt(plan(year="2027", address="1 TEST ST,  CHICAGO"))
    assert filing_prompt.FILER_URL.format(year="2027") in text
    assert "PIN: **99-01-001-001-0000** (1 TEST ST, CHICAGO)" in text
    assert "about **$400,000**" in text
    assert "Desired Market Value: 350,000" in text
    assert "type exactly: `Similar homes assessed lower per sqft`" in text
    assert "How is the Subject Property used?: Single Family" in text


def test_prompt_uses_absolute_attachment_paths():
    text = build_filing_prompt(plan())
    assert f"Appeal Narrative: `{Path('out/n.pdf').resolve()}`" in text


def test_prompt_lists_comparables_in_order_with_note():
    text = build_filing_prompt(plan(comparables_to_select=["A", "B"], comparables_note="Extra."))
    assert "   1. A\n   2. B" in text
    assert "Extra." in text


def test_prompt_without_comparables_says_to_wait():
    assert "don't add anything" in build_filing_prompt(plan())


def test_prompt_notes_only_when_given():
    assert "## Also" not in build_filing_prompt(plan())
    assert "## Also\n\n- Note one" in build_filing_prompt(plan(notes=["Note one"]))


def test_write_filing_prompt(tmp_path):
    path = write_filing_prompt(tmp_path / "p.md", plan())
    assert path.read_text().startswith("I'd like your help")


def test_residential_prompt_goes_straight_to_the_filer_and_checks_close_date():
    text = build_filing_prompt(plan())
    assert filing_prompt.FILER_URL.format(year="2026") in text
    assert "Close Date is before today" in text
    assert "don't click \"Start Filing\"" in text
    assert "mapped on the Residential filer" not in text
    assert "Don't add other PINs." in text


def test_condo_prompt_starts_from_available_filings():
    text = build_filing_prompt(plan(filing_type=filing_prompt.CONDO_FILING))
    assert filing_prompt.AVAILABLE_FILINGS_URL in text
    assert '"Condo/Coop Assessment Appeal (2026)"' in text
    assert "mapped on the Residential filer" in text
    assert "CCAO_APPEAL_RES" not in text


def test_prompt_puts_additional_pins_on_the_same_appeal():
    text = build_filing_prompt(plan(additional_pins=[("99-01-001-001-0001", "parking space P1",
                                                       20000.0, 18000)]))
    assert "**99-01-001-001-0001** (parking space P1): county value about $20,000, desired 18,000" in text
    assert "Combined: county value about $420,000, desired 368,000" in text
    assert "On Additional PINs, add the other PIN(s)" in text
    assert "or 368,000 if it asks for one combined figure" in text


def test_remove_stale_prompt(tmp_path, capsys):
    path = tmp_path / "old.md"
    assert filing_prompt.remove_stale_prompt(path, "why") is False
    path.write_text("old")
    assert filing_prompt.remove_stale_prompt(path, "no longer supported") is True
    assert not path.exists()
    assert "no longer supported" in capsys.readouterr().out
