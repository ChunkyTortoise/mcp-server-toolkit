# ADR-0011: Require Python 3.11.5 to take the patched soupsieve

Status: Accepted
Date: 2026-12-24

Written after the change merged (#115, 2026-12-21).

## Problem

The web scraping server passes a caller's CSS selector to soupsieve
(`soup.select(css_selector)` in `web_scraping/scraper.py`). Advisory
GHSA-mmhr-3c5m-f64f (high) lets a crafted selector take polynomial time. It affects
every soupsieve release before 4.0.0, and 4.0.0 and later require Python 3.11.5 or
newer. The package declared Python 3.10 as its minimum.

## Options

1. **Keep the 3.10 floor.** Nobody has to upgrade Python. Installs below 3.11.5 can only
   resolve a soupsieve with the known denial of service.
2. **Split the requirement with environment markers.** Patched soupsieve on 3.11.5 and
   newer, the old one below. Older interpreters keep working and stay exposed, and the
   lockfile carries two resolutions.
3. **Filter selectors in the server.** No version change, but the filter has to
   recognise every slow pattern that the advisories describe, including future ones.
4. **Raise the floor to 3.11.5.**

## Decision

Option 4. A selector comes from the caller, so the server should not run it on a parser
with a known denial of service, and a filter of our own would be a weaker fix than the
upstream one.

## Consequences

- Python 3.10, and 3.11.0 to 3.11.4, can no longer install new versions of the package.
  This is a breaking change and the changelog lists it as one.
- The lockfile resolves soupsieve 4.1.5. The package sets no soupsieve requirement of
  its own (it arrives through `beautifulsoup4`), so an existing environment keeps an
  older copy until it is upgraded.
