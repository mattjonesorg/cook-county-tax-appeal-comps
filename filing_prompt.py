"""
Write a prompt to paste into Claude Desktop so Claude, using its Chrome
integration (Claude in Chrome), can fill in Cook County's online appeal
filer from this tool's output.

The prompt keeps a person in charge: they log in themselves, Claude fills in
only the values written here, stops to ask whenever the form doesn't match,
and never clicks the final submit button.
"""
from dataclasses import dataclass, field
from pathlib import Path

# The Assessor's filing portal. Each kind of appeal is its own "filing type"
# there; the residential one has a known direct link (the suffix is the tax
# year), the others are reached from the Available Filings list.
AVAILABLE_FILINGS_URL = "https://propertytaxfilings.cookcountyil.gov/Pub/AvailableFilings"
FILER_URL = "https://propertytaxfilings.cookcountyil.gov/Filing/FilingType/Info/CCAO_APPEAL_RES_{year}"
BOR_PORTAL_URL = "https://appeals.cookcountyboardofreview.com/"

RESIDENTIAL_FILING = "Residential Assessment Appeal"
CONDO_FILING = "Condo/Coop Assessment Appeal"


@dataclass
class FilingPlan:
    pin_dash: str
    address: str
    year: str
    current_market_value: float
    desired_market_value: float
    # (checkbox label, text for its "Explain" box)
    reasons: list[tuple[str, str]]
    property_use: str
    # (attachment slot on the Attachments tab, file to upload)
    attachments: list[tuple[str, Path]]
    # PINs to add on the Comparables Select tab, in priority order
    comparables_to_select: list[str] = field(default_factory=list)
    comparables_note: str = ""
    notes: list[str] = field(default_factory=list)
    # Which of the Assessor's filing types to use (see the constants above).
    filing_type: str = RESIDENTIAL_FILING
    # Other PINs of the same property, filed on the same appeal:
    # (PIN with dashes, short description, current market value, desired market value)
    additional_pins: list[tuple[str, str, float, float]] = field(default_factory=list)


def build_filing_prompt(plan: FilingPlan) -> str:
    address = " ".join(plan.address.split())
    reasons = "\n".join(
        f'   - Check "{label}". In its "Explain \'{label}\'" box, type exactly: `{text}`'
        for label, text in plan.reasons
    )
    attachments = "\n".join(
        f"   - {slot}: `{path.resolve()}`" for slot, path in plan.attachments
    )
    if plan.comparables_to_select:
        pins = "\n".join(f"   {i}. {pin}" for i, pin in enumerate(plan.comparables_to_select, 1))
        comparables = (
            "4. **Comparables Select** (appears only because Lack of Uniformity is checked). "
            "Click \"Find Comparables\" with the default criteria. In the results, check the "
            "box for each of these PINs that appears, then click \"Add Selected Parcel(s)\":\n"
            f"{pins}\n"
            "   If a PIN isn't in the results, don't search for substitutes; tell me which "
            "ones were missing."
            + (f" {plan.comparables_note}" if plan.comparables_note else "")
        )
    else:
        comparables = (
            "4. **Comparables Select**: if this tab appears, don't add anything; tell me it "
            "appeared and wait."
        )
    if plan.filing_type == RESIDENTIAL_FILING:
        where = (
            f"Open {FILER_URL.format(year=plan.year)}\n\n"
            f"It should be headed \"{plan.filing_type}\" for tax year {plan.year} (the heading may "
            "read \"Real Estate Assessed Valuation Appeal (Residential)\")."
        )
        tab_note = ""
    else:
        where = (
            f"Open {AVAILABLE_FILINGS_URL} and choose \"{plan.filing_type} ({plan.year})\". "
            "Don't use the Residential appeal: it's for houses and small buildings, not this "
            "property."
        )
        tab_note = (
            f"\nThese steps were mapped on the Residential filer. The {plan.filing_type} filer may "
            "name or order its tabs differently: match fields by meaning, and if one has no "
            "counterpart here, ask me.\n"
        )
    total_current = plan.current_market_value + sum(p[2] for p in plan.additional_pins)
    total_desired = plan.desired_market_value + sum(p[3] for p in plan.additional_pins)
    if plan.additional_pins:
        extra = "\n".join(
            f"   - **{pin}** ({label}): county value about ${cur:,.0f}, desired {want:,.0f}"
            for pin, label, cur, want in plan.additional_pins
        )
        pins_section = (
            f"- This appeal also covers the property's other PIN(s), filed together on the same "
            f"appeal (the Board of Review requires all PINs of one property on one complaint):\n"
            f"{extra}\n"
            f"- Combined: county value about ${total_current:,.0f}, desired {total_desired:,.0f}."
        )
        pin_step = (
            "enter the primary PIN above where asked. On Additional PINs, add the other PIN(s) "
            "listed above, and only those. If the form wants a Desired Market Value per PIN, use "
            "the per-PIN values above; if it wants one figure for the whole appeal, use the "
            f"combined {total_desired:,.0f}. If it gives no way to add them, tell me."
        )
        desired_line = (f"Desired Market Value: {plan.desired_market_value:,.0f} for the primary "
                        f"PIN, or {total_desired:,.0f} if it asks for one combined figure")
    else:
        pins_section = ""
        pin_step = "enter the PIN above where asked. Don't add other PINs."
        desired_line = f"Desired Market Value: {plan.desired_market_value:,.0f}"

    notes = ("\n## Also\n\n" + "\n".join(f"- {n}" for n in plan.notes) + "\n") if plan.notes else ""

    return f"""I'd like your help filing my Cook County property tax appeal in Chrome. I'll be \
watching and will make the final submission myself.

## Ground rules

- **I log in myself.** If you reach a sign-in or account-creation page, stop and ask me to \
do it. Never type, read back or store a password.
- **Never click the final Submit / File / Certify button**, and don't tick any certification \
or "I agree" box on my behalf. Stop on the final review page and tell me it's ready.
- **Enter only the values below.** If the form asks for anything else (contact details, \
ownership, representation, anything I haven't given you), ask me.
- **Stop and ask** if a page, field or option doesn't match these instructions, if a value \
won't fit, or if you see an error. Don't guess or work around it.
- Don't pay anything, change account settings, or file an appeal for any other PIN.

## Where

{where}

**Check the filing window before entering anything.** The Assessor's site doesn't say when a \
township is closed: it still shows "Start Filing" after the deadline. In the PIN search \
results, read the row's Township and Close Date. If the Close Date is before today, or is \
blank, stop and tell me; don't click "Start Filing". (The appeal may then belong at the \
Board of Review, {BOR_PORTAL_URL}, which has its own dates. Don't go there: tell me, and I'll \
decide.)

## The appeal

- PIN: **{plan.pin_dash}** ({address})
- The county's Fair Market Value should show as about **${plan.current_market_value:,.0f}**. \
If it shows something quite different, stop and tell me.
- Desired Market Value: **{plan.desired_market_value:,.0f}**
{pins_section}
## Tab by tab
{tab_note}
1. **Activity Window, Verify Parcel, Primary PIN, Additional PINs, Filer, Property \
Characteristics**: {pin_step} Where the form shows the county's details for the property, read them to me so I can confirm they're right; \
don't change them. For anything about me (name, address, phone, email, owner or attorney), \
ask me.
2. **Appeal Application**:
   - {desired_line}
{reasons}
   - Leave every other reason unchecked.
   - How is the Subject Property used?: {plan.property_use}
   - Field Check Request: No
3. The "Explain" boxes cut off at 40 characters; the texts above fit. Don't add to them.
{comparables}
5. **Comparables**: nothing to enter. Tell me how many comparables it lists.
6. **Attachments**: upload these files in these slots:
{attachments}
   If there's no slot with a matching name, ask me where it should go.
7. **Submit / review page**: stop here. Don't submit. Give me a short summary of everything \
you entered and anything that looked off.
{notes}
"""


def remove_stale_prompt(path: Path, why: str) -> bool:
    """Delete a filing prompt an earlier run left behind, so nobody pastes
    instructions this run no longer stands behind."""
    if path.exists():
        path.unlink()
        print(f"  removed {path}: {why}")
        return True
    return False


def write_filing_prompt(path: Path, plan: FilingPlan) -> Path:
    path.write_text(build_filing_prompt(plan))
    return path
