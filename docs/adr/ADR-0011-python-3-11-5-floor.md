# ADR-0011: Require Python 3.11.5 to take the patched soupsieve

Status: Accepted
Date: 2026-12-24

Written after the change merged (#115, 2026-12-21).

## Problem

The web scraping server fetches a caller's URL and runs the caller's CSS selector on the
parsed page with soupsieve (`soup.select(css_selector)` in `web_scraping/scraper.py`).
Advisory GHSA-mmhr-3c5m-f64f (high) says matching a selector with the descendant combinator
(`a b`) takes polynomial time in the nesting depth of the document, one degree higher for
each extra combinator. An ordinary selector such as `section div div` is enough, and whoever
controls the document can make it deeply nested: about 1 KB can keep a worker busy for close
to a minute. The server does not limit page size or nesting depth before selecting. The
advisory affects every soupsieve release before 4.0.0, and 4.0.0 and later require Python
3.11.5 or newer. The package declared Python 3.10 as its minimum.

## Options

1. **Keep the 3.10 floor.** Nobody has to upgrade Python. Installs below 3.11.5 can only
   resolve a soupsieve with the known denial of service.
2. **Split the requirement with environment markers.** Patched soupsieve on 3.11.5 and
   newer, the old one below. Older interpreters keep working and stay exposed, and the
   lockfile carries two resolutions.
3. **Apply the advisory's workarounds in the server.** No version change: restrict
   descendant combinators in selectors, limit the size and depth of pages, or run selection
   in a process that can be stopped after a time limit. Each either narrows what a caller can
   scrape or adds code the server has to maintain.
4. **Raise the floor to 3.11.5.**

## Decision

Option 4. The page comes from whatever site the caller names and the selector comes from the
caller, so the server controls neither and should not match them with a release that has this
denial of service. The upstream fix leaves results unchanged, and the workarounds would be a
weaker fix.

## Consequences

- Python 3.10, and 3.11.0 to 3.11.4, can no longer install new versions of the package.
  This is a breaking change and the changelog lists it as one.
- The lockfile resolves soupsieve 4.1.5. The package sets no soupsieve requirement of
  its own (it arrives through `beautifulsoup4`), so an existing environment keeps an
  older copy until it is upgraded.
