# T05 Normalisation of amounts and dates, money math

Status: todo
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
