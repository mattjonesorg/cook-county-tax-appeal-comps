# Cook County Tax Appeal Comps

Find Cook County property tax appeal comparables for a given PIN, straight
from the county's own ArcGIS and open-data APIs -- no manual CSV export from
CookViewer required.

Live in DuPage County instead? See the
[DuPage County version](https://github.com/mattjonesorg/dupage-county-tax-appeal-comps).

## Quick start

```
python3 comps.py 16-07-204-019-0000
python3 comps.py 16072040190000 --out-dir output/custom-run
```

Requires `requests`, `pandas`, `reportlab`, and `Pillow`
(`pip install requests pandas reportlab Pillow`).

Give it a PIN (PIN10 or PIN14, with or without dashes) and it will:

1. Look up the property's own characteristics (class, construction type,
   square footage, age, assessed value) and exact parcel geometry from the
   Assessor's `CookViewer3Parcels` ArcGIS layer.
2. Search for comparable properties using the same default criteria
   CookViewer's own "Comparable Properties" tool applies: same class,
   township, and Assessor neighborhood code; within 0.5 miles; within 10% of
   building/land square footage; within 15 years of building age; same
   construction type.
3. Cross-reference each comp against two more Cook County Open Data
   datasets:
   - **Assessor - Parcel Sales** -- flags a comp if it sold in the last 5
     years for less than its current assessment implies (scaled to Cook
     County's 10% residential assessment level).
   - **Board of Review Appeal Decision History** -- flags a comp if it was
     already reduced on a prior appeal (the strongest evidence: the County
     has already agreed that PIN was over-assessed), and reports your own
     property's last appeal outcome for context.
4. Filters to comps assessed *lower* per square foot than your property,
   ranks the strongest evidence first, and writes CSVs plus a ready-to-use
   narrative.
5. Suggests field-by-field answers for Cook County's own online appeal
   filer: a Desired Market Value derived from the strongest comps, which
   "Reason(s) for Appeal" checkboxes to select and draft text for each
   required "Explain ..." box on the Appeal Application page, and which
   specific PINs to search for and add on the Comparables Select page.
6. Builds a PDF of the narrative -- ready for the "Appeal Narrative"
   attachment -- with a Cook County assessor field photo of your property
   and each cited comp (same photos CookViewer links to as "Historical
   Photo"), capped at the filer's own 6-comp limit and compressed to stay
   well under its 10MB attachment size cap.

Pass `--no-enrich` to skip the sales/appeal-history lookups (faster, but
without the extra evidence). Pass `--no-photos` to skip fetching photos
for the PDF (faster; the PDF is still built, just without images).

The suggested Desired Market Value defaults to the *25th percentile* $/sqft
of the strongest comps -- below the median, since a plain median ask tends
to be too generous a starting point. Pass `--target-percentile` (0-100) to
move it: 50 = median (more conservative, hardest to dismiss); lower than 25
pushes further toward the cheapest comps for a more aggressive ask, at the
cost of leaning on fewer, more extreme comps (`--target-percentile 0` uses
the single lowest comp).

### Output

By default, results are written to `output/<assessment year>/` (the year is
read from the property's own assessment data, e.g. `output/2026/`; override
with `--out-dir`). For PIN `16-07-204-019-0000` that's:

- `16072040190000-my-property.csv` -- your property's own data
- `16072040190000-comparables-all.csv` -- every comp found, before filtering
- `16072040190000-comparables-building.csv` -- comps cheaper per sqft of
  building value than yours, sorted strongest-evidence-first
- `16072040190000-comparables-land.csv` -- same, for land value per sqft
- `16072040190000-appeal-notes.txt` -- narrative summary explaining why each
  comp is comparable (class, construction, size/age deltas) and what
  evidence backs it, ready to paste into an appeal filing
- `16072040190000-appeal-form-answers.txt` -- suggested answers for Cook
  County's online appeal filer: Desired Market Value, which Reason(s) for
  Appeal checkboxes to select, draft text for each "Explain ..." box, and
  which PINs to search for and add on the Comparables Select page
- `16072040190000-appeal-narrative.pdf` -- the narrative as a PDF exhibit,
  with a field photo of your property and each cited comp -- upload this
  directly as the "Appeal Narrative" attachment
- `16072040190000-comparable-pins.txt` -- just the PIN, address, and city/
  zip for the top (up to 6) comps -- upload this as the required
  "Comparable Property PIN(s)" attachment

`output/` contains real property data and is gitignored -- it's never
committed to this repo.

## Condos and parking spaces (class 299)

Give it a condo unit's PIN, or a deeded parking space's, the same way:

```
python3 comps.py <condo unit or parking space PIN>
```

The Assessor records no building square footage for a condo unit, so the
house comparison above doesn't apply. Instead the Assessor values the whole
condominium as one building and gives each PIN (every unit and every deeded
parking space) a share of that value equal to its percentage of ownership.
`condo.py` handles these PINs automatically and builds the case from:

1. **Sales in your own building** (Assessor - Parcel Sales, last 3 years).
   A unit sold with its parking space is one deed covering two PINs; the
   tool groups them back into one sale. Each sale, divided by the ownership
   share of what sold, implies a value for the whole building. If the
   building's sales imply less than the Assessor's value, every PIN in it
   is overvalued by the same proportion (**Overvaluation**).
2. **Uniformity inside the building** -- whether your PIN is assessed at
   the same value per 1% of ownership as every other PIN in it.
3. **Uniformity with nearby buildings** -- the Assessor's current values as
   a share of sale price, for condo sales within 0.5 miles in your Assessor
   neighborhood, in buildings built within 15 years of yours. Prices move
   year to year while the assessment stays put, so each sale in your
   building is compared only with nearby sales from the same year. If your
   building is assessed noticeably closer to its sale prices than its
   neighbors are, that's a **Lack of Uniformity** case.

Ownership shares, parking flags and year built come from the Assessor's
Condominium Unit Characteristics dataset. If none of these arguments holds
up, `*-appeal-form-answers.txt` says plainly not to file, and warns you if
sales in your building came in *above* the Assessor's value (the Board of
Review can raise an assessment as well as lower it).

**How strong the case is at the Board of Review.** The Board's appeal
checklist ([D3 Appeal Checklist, 2023](https://www.cookcountyboardofreview.com/sites/g/files/ywwepo261/files/document/file/2023-09/D3_Appeal_Checklist_9-18-2023.pdf))
bases condo appeals on sales in the subject's own building in the past 3
years, or an appraisal when sales are few, and allows a uniformity analysis
only for buildings of 4 units or fewer. So when the *only* argument is the
comparison with nearby buildings and the building has more than 4 units,
the form answers mark the case **WEAK** and suggest an appraisal instead.
The Assessor may weigh it differently.

**Parking spaces and other PINs of the same property.** A deeded parking
space has its own PIN, but the Board of Review wants all PINs of one
property on one complaint. Name them with `--with-pin` (repeatable) when you
run the unit's PIN:

```
python3 comps.py <unit PIN> --with-pin <parking space PIN>
```

Every PIN in a condominium shares the building's value, so each extra PIN
gets the same proportional reduction as the unit, and the narrative, form
answers and filing prompt put them all on one appeal.

**Which filer.** The Assessor's portal has a separate "Condo/Coop
Assessment Appeal" filing type (under Available Filings); the Residential
one is for houses and buildings of up to six units. Check the Close Date
shown for your township in the PIN search results before you start: the
site keeps offering "Start Filing" after the deadline has passed. The Board
of Review files separately at
[appeals.cookcountyboardofreview.com](https://appeals.cookcountyboardofreview.com/),
on its own township schedule.

Condo output replaces the comparables CSVs with:

- `<PIN>-building-units.csv` -- every PIN in the condominium, with its
  ownership share, value, and assessed value per 1% of ownership
- `<PIN>-building-sales.csv` -- arm's-length sales in the building and the
  building value each implies
- `<PIN>-neighborhood-sales.csv` -- the nearby condo sales compared against
  (skipped with `--no-enrich`)

The notes, form answers, comparable-PINs list and narrative PDF are written
as for a house. In the filer, condos have no "Comparables Select" step from
this tool: attach the building sales (and neighborhood sales, if cited)
instead.

## Researching before you file

County data says whether your assessment is out of line. It doesn't say
whether a filing window is open, which arguments the Assessor or the Board
of Review currently accepts for your kind of property, or what an appeal
would save you. For that, each run also writes `<PIN>-research-prompt.md`:

1. Paste it into any chat assistant that can search the web (Claude,
   ChatGPT, Gemini -- the prompt is the same for all of them). It carries
   everything the tool established and asks for current filing windows,
   accepted arguments, required documents, the tax rate and equalization
   factor, market direction and a recommendation, each with source URLs,
   as one JSON object in a fixed shape.
2. Save the reply to a file (the whole reply is fine; the JSON block is
   pulled out of it).
3. Rerun with it:

   ```
   python3 comps.py <PIN> --research reply.json
   ```

The reply is checked strictly first: every field's type and allowed values,
real dates, and at least one http(s) source for every claim. If anything is
off, the run stops and lists every problem, so you can ask the assistant to
fix them.

Research can only make the result more cautious or fill in what the county
data didn't know. It can stop the filing prompt (window closed or not yet
open, a "don't file", "wait" or "get an appraisal" verdict, or the Assessor
rejecting every argument the case rests on), add warnings, set the tax year
and filing type the filing prompt uses, and estimate the yearly tax saving
from the rate and factor it found. It can't turn a "don't file" into a
"file". If it suggests a *higher* Desired Market Value, that's used; a
*lower* one is only shown, unless you pass `--accept-research-value`. The
outcome, with every source cited, goes in `<PIN>-research-review.txt` and
at the top of the form answers.

Two more things come from the county directly, without research: the
exemptions on your PIN (read from the Assessor's public PIN page) and, for
condos, the building's appeal history at the Assessor and the Board of
Review. If every PIN in your building has been appealed together by an
attorney, that's usually the condo association -- worth asking about before
you file on your own.

## Letting Claude fill in the filer

When there's a case to make, the tool also writes
`<PIN>-claude-filing-prompt.md`. Paste it into Claude Desktop with Claude in
Chrome connected, and Claude will work through the county's online filer
tab by tab using this run's values and attaching this run's files (by
absolute path, so leave `output/` where it is).

The prompt keeps you in charge: you log in yourself, Claude enters only the
values in the prompt, asks you for anything personal (name, contact
details, ownership), stops to ask whenever the page doesn't match, and
never clicks the final submit button or ticks a certification box -- it
stops on the review page and summarizes what it entered. It also has Claude
check the township's Close Date first and stop if it has passed. Condo
prompts send Claude to the Condo/Coop filing type and add any `--with-pin`
PINs on the Additional PINs tab. Read the prompt
before pasting it; it's plain text, so you can change the Desired Market
Value or anything else first.

No prompt is written when the tool recommends not filing.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

The tests are unit tests only: every county API call is mocked with made-up
data, so they run offline in about a second, and any unmocked network call
fails the test. `pytest` reports line coverage and fails below 80%.

## Filing your appeal

Once you have the output files, file at
[propertytaxfilings.cookcountyil.gov](https://propertytaxfilings.cookcountyil.gov/Filing/FilingType/Info/CCAO_APPEAL_RES_2026)
(the URL's `_RES_2026` suffix is tax-year-specific -- if you're filing in a
different year, start from the Assessor's site and look for the current
year's residential appeal filing). The filer is a multi-tab Tyler
Technologies form; here's what each tab needs and where it comes from:

1. **Activity Window / Verify Parcel / Primary PIN / Additional PINs /
   Filer / Property Characteristics** -- your own account, contact, and
   parcel-verification info. Nothing from this tool is needed here; just
   confirm the property details the county already has on file match
   reality (correct this first if they don't -- a "Property Description
   Error" is a different appeal basis than uniformity).
2. **Appeal Application** -- use `*-appeal-form-answers.txt` directly:
   Desired Market Value, which "Reason(s) for Appeal" checkboxes to check,
   and the short text for each "Explain ..." box (that box is capped at 40
   characters -- paste it exactly, don't try to add more).
3. **Comparables Select** -- click "Find Comparables" with the default
   criteria, then check the boxes for the PINs listed in the "Comparables
   Select tab" section of `*-appeal-form-answers.txt` (already in priority
   order) and click "Add Selected Parcel(s)."
4. **Comparables** -- just review; the county's own numbers here should
   match what this tool already computed. Nothing to enter.
5. **Attachments** -- upload `*-appeal-narrative.pdf` as the "Appeal
   Narrative" attachment, and `*-comparable-pins.txt` as the required
   "Comparable Property PIN(s)" attachment.
6. **Submit** -- review everything and file.

## Why this approach

Cook County's residential appeals are won mainly on the **lack-of-uniformity**
argument: comparable properties (same class, same Assessor neighborhood,
similar size/age/construction) assessed lower per square foot than yours.
3-5 strong comps beats a long list of loosely-similar ones, and a comp that
was *already* reduced on appeal or sold recently below its implied
assessment is much harder for the Board of Review to argue with than a
comp that just happens to have a lower $/sqft.
