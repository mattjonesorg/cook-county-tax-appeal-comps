"""
The research round trip: facts the county data can't give, gathered by any
chat assistant with web access (Claude, ChatGPT, Gemini), pasted back as JSON.

1. comps.py writes <PIN>-research-prompt.md: everything the tool established
   (its analysis, exemptions, the building's appeal history) plus questions
   only current web sources can answer -- filing windows, which arguments
   each body accepts, the tax rate -- and the exact JSON shape to answer in.
2. The person pastes it into an assistant and saves the JSON reply.
3. comps.py <PIN> --research reply.json checks that reply strictly and
   applies it.

Research can only make the tool more cautious or fill in what it didn't
know. It can block a filing prompt, add warnings, raise the Desired Market
Value or name the right filer and tax year. It can't turn a "don't file"
into "file", and a lower value it suggests is shown, not used, unless the
person passes --accept-research-value.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pandas as pd
import requests

ASSESSOR_PIN_PAGE = "https://www.cookcountyassessor.com/pin/{pin}"
ASSESSOR_APPEALS_DATASET = "https://datacatalog.cookcountyil.gov/resource/y282-6ig3.json"
BOR_APPEALS_DATASET = "https://datacatalog.cookcountyil.gov/resource/7pny-nedm.json"

SCHEMA_VERSION = 1
MAX_RESEARCH_AGE_DAYS = 30
ASSESSMENT_LEVEL = 0.10

BODIES = ("assessor", "board_of_review")
WINDOW_STATUSES = ("open", "not_yet_open", "closed", "unknown")
ARGUMENTS = (
    "in_building_sales",        # condo: sales in the subject's own building
    "in_building_uniformity",   # condo: unit assessed unevenly within its building
    "neighborhood_uniformity",  # condo: building assessed higher vs. sales than nearby buildings
    "comparable_uniformity",    # house: similar properties assessed lower per sqft
    "comparable_sales",         # house: comparable sales below assessment
    "appraisal",
    "other",
)
ACCEPTANCE = ("yes", "limited", "no", "unknown")
VERDICTS = ("file", "do_not_file", "get_appraisal", "wait")
MARKET_DIRECTIONS = ("rising", "flat", "falling", "unknown")

# condo.py case kinds -> the argument names above
CONDO_CASE_ARGUMENTS = {
    "overvaluation": "in_building_sales",
    "in_building": "in_building_uniformity",
    "neighborhood_uniformity": "neighborhood_uniformity",
}

EXEMPTION_NAMES = ("Senior Freeze", "Disabled Persons", "Disabled Veterans", "Returning Veterans",
                   "Longtime Homeowner", "Homeowner", "Senior")


class ResearchError(ValueError):
    """The pasted research doesn't match the expected shape. .problems lists why."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# ---------------------------------------------------------------------------
# County facts the script can fetch itself
# ---------------------------------------------------------------------------

def fetch_assessor_page_facts(pin14: str) -> dict:
    """Exemptions by year, tax code and next reassessment year, read from the
    Assessor's public PIN page. Returns {} if the page can't be read or its
    layout has changed -- these are context, not evidence."""
    try:
        resp = requests.get(ASSESSOR_PIN_PAGE.format(pin=pin14), timeout=30,
                            headers={"User-Agent": "Mozilla/5.0"})
    except requests.RequestException:
        return {}
    if not resp.ok:
        return {}
    return parse_assessor_page(resp.text)


def parse_assessor_page(html: str) -> dict:
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    facts = {}
    m = re.search(r"Next Scheduled Reassessment (\d{4})", text)
    if m:
        facts["next_reassessment"] = int(m.group(1))
    m = re.search(r"Taxcode (\d+)", text)
    if m:
        facts["tax_code"] = m.group(1)
    m = re.search(r"Exemption History & Status (.*?) Appeal History", text)
    if m:
        exemptions = parse_exemption_table(m.group(1))
        if exemptions:
            facts["exemptions"] = exemptions
    return facts


def parse_exemption_table(segment: str) -> dict:
    """'Homeowner Senior ... 2025 Yes N/A ... 2024 ...' -> {2025: {'Homeowner': 'Yes', ...}}"""
    first_year = re.search(r"\b20\d\d\b", segment)
    if not first_year:
        return {}
    header_text = segment[:first_year.start()]
    found = []
    for name in EXEMPTION_NAMES:
        for hit in re.finditer(rf"\b{re.escape(name)}\b", header_text):
            if not any(s <= hit.start() < e for s, e, _ in found):
                found.append((hit.start(), hit.end(), name))
    headers = [name for _, _, name in sorted(found)]
    table = {}
    for year, values in re.findall(r"\b(20\d\d)((?: (?:Yes|No|N/A))+)", segment[first_year.start():]):
        cells = values.split()
        if len(cells) == len(headers):
            table[int(year)] = dict(zip(headers, cells))
    return table


def fetch_building_appeal_history(pins: list[str]) -> list[dict]:
    """Appeals at the Assessor and the Board of Review covering these PINs,
    one row per body, year and case. Reads only value and outcome fields --
    never appellant names or addresses."""
    if not pins:
        return []
    pin_list = "(" + ",".join(f"'{p}'" for p in pins) + ")"
    rows = []
    resp = requests.get(ASSESSOR_APPEALS_DATASET, params={
        "$select": "pin,year,case_no,appeal_type,change,mailed_tot,certified_tot,agent_code",
        "$where": f"pin in {pin_list}", "$limit": 5000,
    }, timeout=30)
    resp.raise_for_status()
    a = pd.DataFrame(resp.json())
    if not a.empty:
        for col in ("mailed_tot", "certified_tot"):
            a[col] = pd.to_numeric(a[col], errors="coerce")
        a["case_no"] = a.get("case_no", pd.Series(dtype=str)).fillna("")
        for (year, case), g in a.groupby(["year", "case_no"]):
            rows.append(_history_row("assessor", year, case, g, "mailed_tot", "certified_tot",
                                     g["change"].iloc[0] if "change" in g else "",
                                     g.get("agent_code", pd.Series(dtype=str)).notna().any()))
    resp = requests.get(BOR_APPEALS_DATASET, params={
        "$select": "pin,tax_year,result,assessor_totalvalue,bor_totalvalue,attorneycode",
        "$where": f"pin in {pin_list}", "$limit": 5000,
    }, timeout=30)
    resp.raise_for_status()
    b = pd.DataFrame(resp.json())
    if not b.empty:
        for col in ("assessor_totalvalue", "bor_totalvalue"):
            b[col] = pd.to_numeric(b[col], errors="coerce")
        for (year, result), g in b.groupby(["tax_year", "result"]):
            codes = g.get("attorneycode", pd.Series(dtype=str))
            represented = bool(codes.notna().any() and (codes.astype(str) != "0").any())
            rows.append(_history_row("board_of_review", year, "", g, "assessor_totalvalue",
                                     "bor_totalvalue", result, represented))
    return sorted(rows, key=lambda r: (r["tax_year"], r["body"]))


def _history_row(body, year, case, g, before_col, after_col, result, represented) -> dict:
    before, after = g[before_col].sum(), g[after_col].sum()
    return {
        "body": body, "tax_year": int(float(year)), "case": case, "pins": int(g["pin"].nunique()),
        "assessed_before": float(before), "assessed_after": float(after),
        "pct_change": round(float(after / before - 1), 4) if before else None,
        "result": str(result), "represented": bool(represented),
    }


def history_lines(history: list[dict], building_pins: int | None = None) -> list[str]:
    lines = []
    for h in history:
        body = "Assessor" if h["body"] == "assessor" else "Board of Review"
        scope = (f"all {h['pins']} PINs" if building_pins and h["pins"] == building_pins
                 else f"{h['pins']} PIN(s)")
        change = (f"{h['pct_change']:+.2%}" if h["pct_change"] else "no change")
        who = ", by an attorney/tax representative" if h["represented"] else ""
        lines.append(f"  {h['tax_year']} {body}: {scope}{who}; {h['result'] or 'decided'} "
                     f"(${h['assessed_before']:,.0f} -> ${h['assessed_after']:,.0f} assessed, {change})")
    return lines


def exemption_lines(exemptions: dict) -> list[str]:
    lines = []
    for year in sorted(exemptions, reverse=True):
        have = [name for name, v in exemptions[year].items() if v == "Yes"]
        lines.append(f"  {year}: {', '.join(have) if have else 'none'}")
    return lines


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------

RESPONSE_TEMPLATE = {
    "schema_version": SCHEMA_VERSION,
    "pin": "<the PIN above, with dashes>",
    "researched_on": "YYYY-MM-DD",
    "filing_windows": [{
        "body": "assessor | board_of_review",
        "tax_year": 2027,
        "township": "<township>",
        "status": "open | not_yet_open | closed | unknown",
        "opens": "YYYY-MM-DD or null",
        "closes": "YYYY-MM-DD or null",
        "filing_type_name": "<exact name of the online filing type for this property, or null>",
        "url": "<where to file>",
        "sources": ["<url>"],
    }],
    "accepted_arguments": [{
        "body": "assessor | board_of_review",
        "argument": " | ".join(ARGUMENTS),
        "accepted": " | ".join(ACCEPTANCE),
        "conditions": "<limits, e.g. building size or how many sales>",
        "sources": ["<url>"],
    }],
    "required_documents": [{"body": "assessor | board_of_review", "document": "<name>",
                            "sources": ["<url>"]}],
    "tax_estimate": {"tax_year": 2025, "tax_rate_percent": 0.0, "equalization_factor": 0.0,
                     "sources": ["<url>"]},
    "market_context": {"direction": " | ".join(MARKET_DIRECTIONS), "summary": "<2-3 sentences>",
                       "sources": ["<url>"]},
    "recommendation": {"verdict": " | ".join(VERDICTS), "reasons": ["<reason>"],
                       "suggested_desired_market_value": None, "sources": ["<url>"]},
    "caveats": ["<anything you couldn't confirm>"],
}


def build_research_prompt(facts: dict) -> str:
    template = json.dumps(RESPONSE_TEMPLATE, indent=2)
    facts_json = json.dumps(facts, indent=2, default=str)
    return f"""You're helping me decide whether to appeal a Cook County, Illinois property tax \
assessment, and if so, where and when. I've already pulled the county's own data; the facts \
below come from it. I need you to research what that data can't tell me, using current \
official sources on the web.

## What I already know (from Cook County's data)

```json
{facts_json}
```

## What I need you to find out

1. **Filing windows.** For the Cook County Assessor and the Cook County Board of Review: is \
an appeal window open now, or when does the next one open and close, for this township and \
the next tax year I can still appeal? Give the exact name of the online filing type for this \
kind of property (the Assessor has separate filing types, e.g. residential vs. condominium).
2. **Accepted arguments.** For each body, does it accept each of these arguments for this \
kind of property, and under what conditions: {", ".join(ARGUMENTS[:-1])}? Note any limits \
(building size, number or age of sales, appraisal requirements).
3. **Required documents** for this kind of appeal at each body (forms, affidavits, \
appraisal rules, file format limits).
4. **Tax estimate inputs.** The most recent composite tax rate (percent) for this tax code \
and the state equalization factor ("multiplier") for Cook County, with the tax year they \
apply to. I'll do the math.
5. **Market context.** Is the condo/home market for this neighborhood rising, flat or \
falling since the sales in my data?
6. **Recommendation.** Given all of the above and my facts: file, don't file, get an \
appraisal, or wait for a later window -- and why. If you think a different Desired Market \
Value is better supported, give it; otherwise null.

## Rules

- Use official sources where possible (cookcountyassessor.com, cookcountyboardofreview.com, \
cookcountyclerkil.gov, cookcountytreasurer.com). Every claim needs at least one source URL \
in its "sources" list.
- Don't guess. If you can't confirm something, use "unknown" or null and say so in \
"caveats". If you can't browse the web at all, say so in "caveats" and mark everything \
unknown.
- Dates are YYYY-MM-DD. "researched_on" is today's date.
- Don't repeat my facts back to me except where they change your answer.

## Answer format

Reply with one JSON object and nothing else, in a ```json code block, in exactly this shape \
(the strings with | list the allowed values; lists may have as many entries as you need):

```json
{template}
```
"""


def write_research_prompt(path: Path, facts: dict) -> Path:
    path.write_text(build_research_prompt(facts))
    return path


# ---------------------------------------------------------------------------
# Reading and checking the reply
# ---------------------------------------------------------------------------

def load_research(path: Path, expected_pin_dash: str) -> dict:
    """Read a pasted reply (bare JSON, or JSON inside a ``` block with text
    around it) and check every field. Raises ResearchError listing all
    problems at once."""
    data = extract_json_object(Path(path).read_text())
    problems = validate_research(data, expected_pin_dash)
    if problems:
        raise ResearchError(problems)
    return data


def extract_json_object(raw: str) -> dict:
    """The reply as pasted: bare JSON, JSON in a ``` block, or -- the usual
    case when copied out of a chat window, which drops the fences -- JSON
    somewhere in the middle of prose. Takes the first {...} that parses and
    looks like a research reply."""
    decoder = json.JSONDecoder()
    first_error = None
    for match in re.finditer(r"\{", raw):
        try:
            obj, _ = decoder.raw_decode(raw, match.start())
        except json.JSONDecodeError as e:
            first_error = first_error or e
            continue
        if isinstance(obj, dict) and "schema_version" in obj:
            return obj
    detail = f": {first_error}" if first_error else ""
    raise ResearchError([f"no JSON research reply found in the file{detail}"])


def validate_research(data, expected_pin_dash: str) -> list[str]:
    p = []
    if not isinstance(data, dict):
        return ["the reply must be a JSON object"]
    if data.get("schema_version") != SCHEMA_VERSION:
        p.append(f"schema_version must be {SCHEMA_VERSION}")
    if re.sub(r"\D", "", str(data.get("pin", ""))) != re.sub(r"\D", "", expected_pin_dash):
        p.append(f"pin is {data.get('pin')!r}, but this run is for {expected_pin_dash}")
    _date(data.get("researched_on"), "researched_on", p, required=True)

    windows = _list(data, "filing_windows", p)
    for i, w in enumerate(windows):
        where = f"filing_windows[{i}]"
        if not isinstance(w, dict):
            p.append(f"{where} must be an object")
            continue
        _enum(w.get("body"), BODIES, f"{where}.body", p)
        _enum(w.get("status"), WINDOW_STATUSES, f"{where}.status", p)
        if not isinstance(w.get("tax_year"), int):
            p.append(f"{where}.tax_year must be a whole year")
        _date(w.get("opens"), f"{where}.opens", p)
        _date(w.get("closes"), f"{where}.closes", p)
        _sources(w, where, p)

    for i, a in enumerate(_list(data, "accepted_arguments", p)):
        where = f"accepted_arguments[{i}]"
        if not isinstance(a, dict):
            p.append(f"{where} must be an object")
            continue
        _enum(a.get("body"), BODIES, f"{where}.body", p)
        _enum(a.get("argument"), ARGUMENTS, f"{where}.argument", p)
        _enum(a.get("accepted"), ACCEPTANCE, f"{where}.accepted", p)
        _sources(a, where, p)

    for i, d in enumerate(_list(data, "required_documents", p)):
        if not isinstance(d, dict):
            p.append(f"required_documents[{i}] must be an object")
            continue
        _sources(d, f"required_documents[{i}]", p)

    tax = data.get("tax_estimate")
    if tax is not None:
        if not isinstance(tax, dict):
            p.append("tax_estimate must be an object or null")
        else:
            for key in ("tax_rate_percent", "equalization_factor"):
                v = tax.get(key)
                if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0):
                    p.append(f"tax_estimate.{key} must be a positive number or null")
            if isinstance(tax.get("tax_rate_percent"), (int, float)) and tax["tax_rate_percent"] > 25:
                p.append("tax_estimate.tax_rate_percent looks like a fraction or a typo (over 25%)")
            _sources(tax, "tax_estimate", p)

    market = data.get("market_context")
    if market is not None:
        if not isinstance(market, dict):
            p.append("market_context must be an object or null")
        else:
            _enum(market.get("direction"), MARKET_DIRECTIONS, "market_context.direction", p)
            if market.get("direction") != "unknown":
                _sources(market, "market_context", p)

    rec = data.get("recommendation")
    if not isinstance(rec, dict):
        p.append("recommendation is required")
    else:
        _enum(rec.get("verdict"), VERDICTS, "recommendation.verdict", p)
        if not rec.get("reasons") or not isinstance(rec.get("reasons"), list):
            p.append("recommendation.reasons must list at least one reason")
        v = rec.get("suggested_desired_market_value")
        if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0):
            p.append("recommendation.suggested_desired_market_value must be a positive number or null")

    if not isinstance(data.get("caveats", []), list):
        p.append("caveats must be a list")
    return p


def _list(data, key, p):
    value = data.get(key, [])
    if not isinstance(value, list):
        p.append(f"{key} must be a list")
        return []
    return value


def _enum(value, allowed, where, p):
    if value not in allowed:
        p.append(f"{where} is {value!r}; expected one of {', '.join(allowed)}")


def _date(value, where, p, required=False):
    if value is None and not required:
        return
    try:
        date.fromisoformat(str(value))
    except ValueError:
        p.append(f"{where} must be a YYYY-MM-DD date, not {value!r}")


def _sources(obj, where, p):
    sources = obj.get("sources")
    if (not isinstance(sources, list) or not sources
            or not all(isinstance(s, str) and re.match(r"https?://", s) for s in sources)):
        p.append(f"{where}.sources must list at least one http(s) URL")


# ---------------------------------------------------------------------------
# Applying it
# ---------------------------------------------------------------------------

def clean_filing_type(name) -> tuple[str | None, bool]:
    """'Condo/Coop Assessment Appeal (2026)' -> 'Condo/Coop Assessment Appeal'.
    The filing prompt adds the year itself. Parentheses that are part of the
    name stay ('... Appeal (Condo/Coop)'). Commentary after the name (' --
    expected name ...', '; not yet posted', '(inferred)') marks it as a guess:
    the name is kept, and the second value says it was annotated."""
    if not name:
        return None, False
    guess = r"expected|inferred|presum|likely|probabl|guess|assum|tbd|not yet|unconfirmed|est\."
    head = re.split(rf"\s+--\s+|\s*;\s*|\s+\((?=[^)]*(?:{guess}))", str(name),
                    maxsplit=1, flags=re.I)[0]
    clean = re.sub(r"\s*\(\d{4}\)\s*$", "", head).strip()
    annotated = head.strip() != str(name).strip()
    return (clean or None), annotated


@dataclass
class ResearchDecision:
    allow_filing_prompt: bool
    desired_mv: float
    year: str | None = None
    filing_type: str | None = None
    blocked: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    offered_lower_value: float | None = None
    annual_savings: float | None = None
    tax_rate_percent: float | None = None
    equalization_factor: float | None = None

    def savings(self, reduction_mv: float) -> float | None:
        """Yearly tax saved by a market value reduction, from the research's
        rate and equalization factor (exemptions ignored)."""
        if self.tax_rate_percent is None or self.equalization_factor is None:
            return None
        return (max(reduction_mv, 0) * ASSESSMENT_LEVEL * self.equalization_factor
                * self.tax_rate_percent / 100)


def apply_research(research: dict, *, arguments: list[str], recommended: bool,
                   current_mv: float, desired_mv: float, accept_lower_value: bool = False,
                   today: date | None = None) -> ResearchDecision:
    """Fold the research into the tool's own result, under the rule that it
    can only make the tool more cautious or fill in what it didn't know."""
    today = today or date.today()
    d = ResearchDecision(allow_filing_prompt=recommended, desired_mv=desired_mv)
    rec = research["recommendation"]

    researched_on = date.fromisoformat(research["researched_on"])
    if (today - researched_on).days > MAX_RESEARCH_AGE_DAYS:
        d.warnings.append(f"The research is from {researched_on} -- over {MAX_RESEARCH_AGE_DAYS} "
                          "days old. Deadlines may have moved; consider redoing it.")

    if not recommended:
        d.blocked.append("The tool's own analysis doesn't support a reduction; research can't "
                         "change that.")
    if rec["verdict"] != "file":
        label = {"do_not_file": "don't file", "get_appraisal": "get an appraisal first",
                 "wait": "wait for a later window"}[rec["verdict"]]
        d.blocked.append(f"The research recommends: {label}.")
    d.notes += [f"Research reasoning: {r}" for r in rec["reasons"]]

    # The filing window. The filing prompt drives the Assessor's filer.
    assessor = [w for w in research.get("filing_windows", []) if w["body"] == "assessor"]
    if not assessor:
        d.blocked.append("The research found no Assessor filing window.")
    else:
        w = max(assessor, key=lambda x: x["tax_year"])
        d.year = str(w["tax_year"])
        d.filing_type, inferred = clean_filing_type(w.get("filing_type_name"))
        if inferred:
            d.warnings.append(f"The research's filing type name for {w['tax_year']} is a guess "
                              f"(\"{w['filing_type_name']}\"); using \"{d.filing_type}\". "
                              "Check it on the Available Filings page.")
        status = w["status"]
        opens = date.fromisoformat(w["opens"]) if w.get("opens") else None
        closes = date.fromisoformat(w["closes"]) if w.get("closes") else None
        if closes and closes < today:
            status = "closed"
        elif opens and opens > today:
            status = "not_yet_open"
        when = (f"opens {opens}" if opens else "opening date unknown") + \
               (f", closes {closes}" if closes else "")
        d.notes.append(f"Assessor window for tax year {w['tax_year']}: {status} ({when}).")
        if status != "open":
            d.blocked.append(f"The Assessor's tax year {w['tax_year']} window isn't open "
                             f"({status}; {when}).")
    for w in research.get("filing_windows", []):
        if w["body"] == "board_of_review":
            dates = ", ".join(x for x in (f"opens {w['opens']}" if w.get("opens") else "",
                                          f"closes {w['closes']}" if w.get("closes") else "") if x)
            d.notes.append(f"Board of Review window for tax year {w['tax_year']}: {w['status']}"
                           + (f" ({dates})" if dates else "") + ".")

    # Whether our arguments are accepted.
    accepted = research.get("accepted_arguments", [])
    for body in BODIES:
        verdicts = {a["argument"]: a for a in accepted if a["body"] == body}
        name = "the Assessor" if body == "assessor" else "the Board of Review"
        rejected = [arg for arg in arguments if verdicts.get(arg, {}).get("accepted") == "no"]
        for arg in arguments:
            a = verdicts.get(arg)
            if a and a["accepted"] in ("no", "limited"):
                argument = f"the {arg.replace('_', ' ')} argument"
                how = (f"doesn't accept {argument}" if a["accepted"] == "no"
                       else f"accepts {argument} only in limited cases")
                cond = f": {a['conditions'].strip()}" if a.get("conditions") else "."
                d.warnings.append(f"{name[0].upper()}{name[1:]} {how}{cond}")
        if body == "assessor" and arguments and len(rejected) == len(arguments):
            d.blocked.append("The Assessor doesn't accept any of the arguments this case rests on.")

    # Desired Market Value: a higher (more conservative) suggestion applies;
    # a lower one needs the person's say-so.
    suggested = rec.get("suggested_desired_market_value")
    if suggested is not None:
        if suggested > desired_mv:
            d.desired_mv = min(float(suggested), current_mv)
            d.warnings.append(f"The research suggests a more conservative Desired Market Value "
                              f"(${suggested:,.0f}); using ${d.desired_mv:,.0f} instead of "
                              f"${desired_mv:,.0f}.")
        elif suggested < desired_mv:
            if accept_lower_value:
                d.desired_mv = float(suggested)
                d.warnings.append(f"Using the research's lower Desired Market Value "
                                  f"(${suggested:,.0f}), as asked with --accept-research-value.")
            else:
                d.offered_lower_value = float(suggested)
                d.notes.append(f"The research suggests a lower Desired Market Value "
                               f"(${suggested:,.0f}). Not used: the county data supports "
                               f"${desired_mv:,.0f}. Pass --accept-research-value to use it.")

    tax = research.get("tax_estimate")
    missing = [k for k in ("tax_rate_percent", "equalization_factor") if tax and tax.get(k) is None]
    if tax and missing:
        d.notes.append(f"No tax saving estimate: the research couldn't confirm the "
                       f"{' or '.join(m.replace('_', ' ') for m in missing)}.")
    elif tax:
        d.tax_rate_percent = tax["tax_rate_percent"]
        d.equalization_factor = tax["equalization_factor"]
        reduction_av = max(current_mv - d.desired_mv, 0) * ASSESSMENT_LEVEL
        d.annual_savings = d.savings(current_mv - d.desired_mv)
        d.notes.append(
            f"Estimated tax saving for this PIN if granted: about ${d.annual_savings:,.0f} a year "
            f"(${reduction_av:,.0f} less assessed value x {tax['equalization_factor']} "
            f"equalization factor x {tax['tax_rate_percent']}% tax rate, tax year "
            f"{tax.get('tax_year', '?')}; exemptions ignored).")

    market = research.get("market_context")
    if market and market.get("direction") != "unknown":
        d.notes.append(f"Market: {market['direction']}. {market.get('summary', '')}".strip())
    d.warnings += [f"Research caveat: {c}" for c in research.get("caveats", [])]

    if d.blocked:
        d.allow_filing_prompt = False
    return d


def review_text(decision: ResearchDecision, research: dict) -> str:
    lines = ["=== Research review ===", ""]
    if decision.allow_filing_prompt:
        lines.append(f"Filing prompt: written, for tax year {decision.year}"
                     + (f", filing type \"{decision.filing_type}\"" if decision.filing_type else "")
                     + f", Desired Market Value ${decision.desired_mv:,.0f}.")
    else:
        lines.append("Filing prompt: NOT written.")
        lines += [f"  * {b}" for b in decision.blocked]
    if decision.warnings:
        lines += ["", "Warnings:"] + [f"  * {w}" for w in decision.warnings]
    if decision.notes:
        lines += ["", "Notes:"] + [f"  * {n}" for n in decision.notes]
    sources = sorted({s for section in (research.get("filing_windows", []),
                                        research.get("accepted_arguments", []),
                                        research.get("required_documents", []))
                      for item in section for s in item.get("sources", [])}
                     | set((research.get("tax_estimate") or {}).get("sources", []))
                     | set(research["recommendation"].get("sources", [])))
    if sources:
        lines += ["", "Sources cited:"] + [f"  {s}" for s in sources]
    docs = research.get("required_documents", [])
    if docs:
        lines += ["", "Documents the research says you'll need:"]
        lines += [f"  * {d.get('document')} ({d.get('body')})" for d in docs]
    return "\n".join(lines)
