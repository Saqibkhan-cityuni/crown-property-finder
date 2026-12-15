# Crown Property Finder

Finds properties in England & Wales that are still registered to **dissolved companies**. These have usually passed to the Crown as *bona vacantia* and can be bought from the Government Legal Department (or the Duchy of Lancaster / Duchy of Cornwall in their areas).

## How it works

1. **Companies House API**: pulls every company dissolved in your date range, filtered to property SIC codes (68100, 68209, 68320, 41100 and so on). It splits the date range automatically to get around the API's 10,000-result cap.
2. **HM Land Registry API**: downloads the free "UK companies that own property in England and Wales" file (about 3 million titles).
3. **Match**: finds every title whose owner is one of those dissolved companies, matching on company number (leading zeros fixed) and falling back to name when the number is missing.
4. **Output** in the `output` folder:
   - `report.html`: open it in your browser to search, filter and sort the matches
   - `matches.csv`: the same data for Excel
   - `dissolved_companies.csv`: the Companies House list, which you can reuse with `--companies-file`

## One-off setup (about 15 minutes, both free)

1. **Companies House key**: register at https://developer.company-information.service.gov.uk/, create an application, and add a **REST** API key.
2. **Land Registry key**: create an account at https://use-land-property-data.service.gov.uk/, open the dataset "UK companies that own property in England and Wales", accept the licence, and copy your API key from your account page.
3. You need Python 3.9 or newer. Nothing else needs installing.

## Run it

```bash
# Try it on made-up data first
python3 crown_property_finder.py --demo

# Real run
export CH_API_KEY="your-companies-house-key"
export LR_API_KEY="your-land-registry-key"
python3 crown_property_finder.py --from 2015-01-01 --to 2026-12-01
```

On Windows PowerShell, use `$env:CH_API_KEY="..."` instead of `export`.

Useful options:

| Option | What it does |
|---|---|
| `--from` / `--to` | Range of dissolution dates (default: the last 12 years) |
| `--sic 68100,68209` | Your own list of SIC codes |
| `--all-sics` | Every dissolved company, not just property ones. Slower, but catches property held by non-property firms |
| `--ccod-file CCOD_FULL_2026_12.zip` | Use a Land Registry file you already downloaded |
| `--companies-file output/dissolved_companies.csv` | Skip Companies House and reuse an earlier list |

Expect the first real run to take a while: the Land Registry file is a large download, and Companies House is called at about 100 requests a minute to stay inside their limit.

## Before you make an offer on a match

- **Buy the title register** (about £7) from https://search-property-information.service.gov.uk/ to check for mortgages and charges. A lender's charge survives dissolution, and the lender may sell first.
- **Check Companies House** (each row links there) for restoration applications or a liquidator.
- **The six-year window**: the company can usually be restored for up to six years after dissolution, which can undo your purchase. The report shows how long is left.
- **Contact the right body**: the Bona Vacantia Division (Government Legal Department) for most of England & Wales, and the Duchy of Lancaster or Duchy of Cornwall in their areas. The "Deal with" column is a rough guide only.
- **Use a solicitor** on every purchase. The Crown sells "as is", with no warranties, and usually asks you to pay its costs.

Scotland and Northern Ireland are not covered, because the Land Registry file is for England & Wales only.

## Hosted on Render

`app.py` is a small password-protected web app that runs this tool on Render:

- It shows the latest report and spreadsheet at your Render web address.
- It checks the Land Registry every 6 hours and reruns the search when a new monthly file is published.
- A "Run a new search now" button starts a run by hand. A full run takes about 15 minutes.

`render.yaml` sets it up: a Starter web service in Frankfurt with a 2 GB disk that keeps the results between restarts. Three secret settings are entered on Render, never in the code:

| Setting | What it is |
|---|---|
| `CH_API_KEY` | Companies House REST API key |
| `LR_API_KEY` | HM Land Registry API key |
| `APP_PASSWORD` | Password for the web page (any user name works) |

## Optional: spot empty or neglected buildings (EPC check)

With an EPC key, the tool looks up each building on the government's Energy Performance Certificate register and adds:

- **EPC rating and date** of the latest certificate
- **Signs of neglect:** no EPC found, an EPC over 10 years old, a poor rating (F or G), or the same owner for 10+ years

These are clues, not proof. A family who has lived somewhere for decades may have no EPC. The report has a "Signs of neglect only" filter. By default only the safer leads (exact number match, restoration window closed) are checked; add `--epc-all` to check everything.

To get a key: go to https://get-energy-performance-data.communities.gov.uk, sign in with GOV.UK One Login, and copy your bearer token from "My account". Then either:

- set `EPC_API_KEY` before running locally, or
- add it as a GitHub Actions secret called `EPC_API_KEY` so the monthly run uses it.


## Free trap checks (step 5)

After matching, the tool runs free checks on every lead whose company was dissolved more than six years ago,
and gives each one a verdict in the report's **Free checks** column:

- **Likely trap**: the house has a leasehold sale on record (someone else owns the house, the company only had the
  ground rent); flats in the building were sold on long leases; the owner is a flat-management or freehold company;
  the company held many houses (usually ground-rent freeholds); new-build homes were sold at the postcode, or on a
  street named like the company, after it bought the land (it probably already built there).
- **Check first**: developer's leftover land, unpaid charges (mortgages) at Companies House, or the address sold
  again after the company bought it.
- **Passed free checks**: none of the above. Still check the free title summary and buy the £7 register before offering.

The report hides likely traps by default. The checks use HM Land Registry Price Paid Data (downloaded during the run)
and the Companies House charges register.
