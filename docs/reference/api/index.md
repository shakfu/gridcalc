# Python API

gridcalc's engine is usable without either frontend. To set inputs, read results and save, start with a `Book`. It opens JSON and `.xlsx` files, and reads and writes cells by defined name or address:

```python
from gridcalc.book import Book

book = Book.open("examples/example_loan.xlsx")
book.run({"Rate": 0.04, "Years": 15}, ["Payment"])   # {'Payment': -2219.06}
```

A `Grid` is the workbook underneath. The solver and goal-seek modules work on it. Cells are addressed by column and row, from 0:

```python
from gridcalc.engine import Grid

g = Grid()
g.jsonload("examples/example_loan.json")
g.recalc()
print(g.cell(1, 1).val)   # B2: 0.05
```

`Book.grid` is the book's `Grid`.

These pages cover the modules that make up that public boundary:

| Module | What it holds |
|---|---|
| [book](book.md) | `Book` -- run a workbook as a function: inputs, outputs, batches and saving |
| [engine](engine.md) | `Grid`, `Sheet`, `Cell`, `Vec`, `NamedRange` -- the workbook model, both recalculation engines, and JSON load/save |
| [formula](formula.md) | The Excel formula language: lexer, parser, AST, evaluator, dependency extraction, error values |
| [opt](opt.md) | Building an LP, MIP, or QP from sheet cells and solving it, with sensitivity, sweeps, and diagnosis |
| [models](models.md) | Cross-tab models: data items, the PuLP-compatible subset, and the runner |
| [goalseek](goalseek.md) | One-dimensional root finding over a `Grid`, with auto-bracketing |
| [config](config.md) | `gridcalc.toml` loading and the parsed `Config` |
| [sandbox](sandbox.md) | AST validation, module classification, and workbook inspection without execution |

Deliberately not documented here: `gridcalc.tui` (the curses layer), `gridcalc.web` (the webview bridge), and `gridcalc.libs.xlsx` (the function library). They are internal to their frontends or, in the library's case, better described by [Excel function coverage](../../function_coverage.md) than by a wall of one-line signatures.

The pages are generated from the source with [mkdocstrings](https://mkdocstrings.github.io/), so the docstrings here are the ones in the code.
