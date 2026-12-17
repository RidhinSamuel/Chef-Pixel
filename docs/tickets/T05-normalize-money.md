# T05 Normalisation of amounts and dates, money math

Status: done (pending review)
Depends on: T02

## Goal
Pure functions, heavily tested, that every other module uses for numbers, dates and totals.

## Files
`agent/normalize.py`, `agent/money.py`, `tests/test_normalize.py`, `tests/test_money.py`.

## Interface
- `parse_amount(s) -> Decimal | None`: `1 234,50`, `1.234,50`, `1,234.50`, `1234.50`, `1 295,00 EUR`,
  `EUR 1,212.50`, `$1,145.00`, `-185,00`, `(185.00)`, non-breaking and thin spaces. Ambiguous
  `1,234` / `1.234`: decide by context (3 digits after a single separator and no other separator
  = thousands); expose `parse_amount(s, hint="fr"|"en")`.
- `parse_quantity`, `parse_price`: like amounts but keep all decimals (`4.785`).
- `detect_currency(text) -> str | None`: `EUR`/`€`, `USD`/`$`/`US$`, `GBP`/`£`, others as ISO code.
- `parse_date(s, country=None) -> date | None`: numeric `dd/mm/yyyy`, `dd.mm.yyyy`, `yyyy-mm-dd`,
  `mm/dd/yyyy` when `country == "US"`; month names in French (with and without accents:
  `decembre`, `décembre`, `fevrier`, `août`/`aout`) and English, abbreviated or not; `1er`.
- `fmt_amount(Decimal) -> "1234.50"`, `fmt_date(date) -> "YYYY-MM-DD"`.
- `money.round2(x)`: `ROUND_HALF_UP`.
- `money.line_amount(qty, price)`, `money.line_tax(amount, rate)`.
- `money.compute_totals(lines) -> (untaxed, tax, total)` per POLICY section 2.
- `money.totals_ok(doc: ExtractedDoc) -> (bool, str)`: printed line totals equal computed ones,
  `untaxed`, `tax`, `total` equal computed ones (exact to the cent). When lines carry no rate, use a
  single printed rate; with mixed rates the lines must carry them.

## Acceptance
- Table-driven tests, at least 40 cases, including half-up cases (`0.005 -> 0.01`,
  `2.675 -> 2.68`) and the P012, P014, P017 samples ("totals follow the per-line method").

## Notes
- `parse_price` / `parse_quantity`: without a hint, one dot followed by 3 digits is a decimal point
  (`4.785`), one comma followed by 3 digits is thousands. Amounts follow the ticket rule (thousands).
  A leading `0` group (`0,785`) is always decimal. Indian grouping (`1,23,456`) returns `None`.
- `parse_date` returns the first date found in the string; when the country's order is impossible
  (`18/12/2026` for a US vendor) the other order is used. Added `date_is_ambiguous(s)` for callers that
  must decide by language (ARCHITECTURE section 10).
- `compute_totals(lines, default_rate=None)` raises `ValueError` when a line has no rate at all.
- `totals_ok`: line rate, else `doc.tax_rate`, else the single rate the other lines carry; with no rate
  printed anywhere, a common EU rate is accepted only if it reproduces the printed tax exactly. Credit
  notes may be printed negative (whole-document sign flip accepted). `total` is required; missing
  `untaxed`/`tax` are not compared.

### Rework after the phase 1 review (findings 12, 13, 14, price deviation)
- Currency codes glued to the number are accepted (`EUR1,212.50`, `1212.50EUR`); letters glued to a
  code are not (`XEUR12` gives None). Zero-width characters inside numbers are removed.
- `parse_price` / `parse_quantity`: with no hint, a comma followed by exactly 3 digits (`17,835`)
  now returns `None` (ambiguous: 17.835 for a French vendor, 17835 for an English one); with
  `hint="fr"` the comma is the decimal separator. T06/T09 must pass the document's hint. A dot
  followed by 3 digits (`4.785`) is still a decimal. Amounts keep the ticket rule (thousands).
  The tester's `test_parse_price_no_hint_comma_three_digits_is_thousands` documents the old
  behaviour and now fails on purpose (contested; left for the tester to re-judge).
- Month names with a 2-digit year: `2 mars 26`, `20 Dec 26` (not when followed by a time: `12h30`).
- `fmt_amount` returns `None` for values of 10^15 and above (never raises).
- `money`: floats raise `TypeError` (Decimal only); values of 10^15 and above, NaN and unusable
  numbers raise `ValueError`, never `InvalidOperation`.
- `totals_ok(doc, rate=None)`: no rate is inferred from the printed tax any more (the 22-rate search
  is gone). Lines without a rate use `doc.tax_rate` (the single rate printed), else `rate` (given by
  the caller, e.g. the vendor country's standard rate), else the single rate the other lines carry.
  One exception: a printed tax of exactly 0 with no rate anywhere is read as 0 %. A document rate
  that differs from a rate printed on lines is an error.
- Shared helper `strip_invisible()` / `has_invisible()` / `INVISIBLE_CHARS` for every module that
  produces text.
