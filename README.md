# gridcalc

[![PyPI](https://img.shields.io/pypi/v/gridcalc)](https://pypi.org/project/gridcalc/) [![Python](https://img.shields.io/pypi/pyversions/gridcalc)](https://pypi.org/project/gridcalc/) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

gridcalc is a spreadsheet you can script, test and optimize. It reads and writes Excel workbooks, runs them from the command line or Python with no Excel installed, and solves optimization models written against sheet data. One engine drives a terminal app, a desktop app and a headless CLI.

What sets it apart:

- **Excel-compatible.** 465 Excel functions, dynamic arrays, tables and structured references, and Excel's 16384 x 1048576 grid. On 282 test workbooks, 99.6% of formula cells match the values Excel saved; read that as an upper bound for unseen files ([details](#run-an-excel-workbook-as-a-function)).

- **A workbook as a function.** Set inputs and read outputs by defined name, from the CLI or the Python `Book` API. A batch writes only the inputs that change between cases, so each case costs one incremental recalculation.

- **Optimization in the sheet.** `:opt` solves LP, MIP and QP models built from cell formulas, as Excel's Solver does, with shadow prices, sweeps and infeasibility diagnosis. Cross-tab models, as in [SolverStudio](https://solverstudio.org), run PuLP, Pyomo, GMPL, MiniZinc or CP-SAT text over named ranges and tables and write the results back to the sheet.

- **Built for AI agents too.** Ask a model to build a sheet or an optimization model from a panel in either app ([guide](docs/guide/ask.md)), or give Claude Code and other clients the engine as an MCP server ([guide](docs/guide/mcp.md)). gridcalc calculates and solves; the model writes the formulas.

- **Python when formulas are not enough.** A workbook can use strict Excel formulas, Excel plus Python calls, or Python expressions with numpy and pandas, and can carry its own Python module.

- **Safe to open.** A workbook's code -- a code block, Python formulas or a solver model -- runs only after you approve it. A model runs in a separate process with time and memory limits, no network access, and no file writes outside a private temporary directory.

- **Two frontends, one engine.** A vim-style terminal app, and a desktop app with menus, a command palette and a model editor. Most commands are one implementation that both dispatch.

- **No third-party runtime dependencies in the core** on Linux and macOS. The HiGHS solver and the xlsx reader are compiled in.

Inspired by Serge Zaitsev's [kalk](https://github.com/zserge/kalk).

![The terminal app: a sales report with IF/MATCH formulas, named ranges, and two spilled array results](https://raw.githubusercontent.com/shakfu/gridcalc/main/docs/media/terminal-large.png)

*The terminal app over `example_excel.json`.*

![The desktop app: the Optimize dialog reporting an optimal solve with shadow prices and RHS ranging](https://raw.githubusercontent.com/shakfu/gridcalc/main/docs/media/webview.png)

*The desktop app solving `example_lp.json` -- the solution is written to the sheet behind the dialog.*

```sh
pip install gridcalc
gridcalc budget.json        # terminal
gridcalc-web budget.json    # desktop window  (needs the [web] extra)
```

**Documentation: <https://shakfu.github.io/gridcalc/>** -- install, tour, formula reference, optimization guide, file format, Python API, and the design notes.

---

## Run an Excel workbook as a function

Give a `.xlsx` model its inputs by defined name, recalculate, and read its outputs by name. Excel is not needed, and nothing opens a window. [`examples/example_loan.xlsx`](examples/example_loan.xlsx) is a loan model with inputs `Rate`, `Years` and `Principal`, and outputs `Payment`, `TotalPaid` and `Schedule` (a spill of year and remaining balance):

```sh
gridcalc examples/example_loan.xlsx --set Rate=0.04 --set Years=15 --get Payment
```

```json
{
  "inputs":  {"Rate": 0.04, "Years": 15},
  "outputs": {"Payment": -2219.06},
  "errors":  []
}
```

Run many cases against one load, from a JSON list of inputs:

```sh
echo '[{"Rate": 0.03}, {"Rate": 0.06, "Years": 20}]' > cases.json
gridcalc examples/example_loan.xlsx --inputs cases.json --get Payment --get Schedule#
```

Or from Python:

```python
from gridcalc.book import Book

book = Book.open("examples/example_loan.xlsx")
book.run({"Rate": 0.04, "Years": 15}, ["Payment"])        # {'Payment': -2219.06}
book.run_many([{"Rate": r / 100} for r in range(1, 10)], ["Payment"])
```

- **Targets** are the workbook's defined names, sheet-local names (`Inputs!Rate`), or cells and ranges (`Out!B2:D9`). `Name#` reads the whole array a formula spills.

- **Values** are JSON: numbers, booleans, `null`, text, and lists of rows for a range. Text input is never read as a formula.

- **Each case starts from the workbook as loaded.** A batch writes only the cells that change between cases, so a case costs one incremental recalculation. On an 18,000-formula model that is about 44 ms, or 12 ms of throughput with `workers=4`.

- **Exit codes:** `0` means the run worked. `2` means an output you named holds an error, such as `#REF!`. `1` means bad input, such as an unknown name or a value of the wrong shape; it is reported before anything is written.

- **Safe by default.** A workbook's code (code blocks, PYTHON-mode cells, solver models) runs only once approved: at the trust prompt, or with `--trust` headless. A solver model also runs in a separate process with time and memory limits, no network access, and no file writes outside a private temporary directory. Excel formulas are capped at Excel's length and nesting limits, and a recalculation stops after 30 s.

- **`--convert out.xlsx`** saves the workbook with the inputs written in.

**How close to Excel?** On 282 workbooks with saved values, gridcalc's result matches the saved value in 79,454 of 79,797 formula cells (99.6%). The workbooks are IronCalc's and pycel's function test suites. They exercise functions at their edges, and gridcalc was fixed against them, so read 99.6% as an upper bound for files it has not seen. What still differs is listed in [`TODO.md`](TODO.md) and [`docs/dev/excel-corpus.md`](docs/dev/excel-corpus.md). Not supported: `.xls`, VBA macros, pivot-table refresh, and external data connections.

Full reference: <https://shakfu.github.io/gridcalc/reference/cli/#named-inputs-and-outputs>

---

## What it gives you

- **Excel-compatible formulas** (`=IF(A1>=B1, A1*0.05, 0)`) and arrays (`=SUM(A1:A10 * B1:B10)`) without leaving the terminal.

- **Multi-sheet workbooks** with cross-sheet refs (`=Sheet2!A1`) and a proper dep graph.

- **Three formula modes** per file: strict Excel, Excel-plus-`py.*`, or full Python `eval` with numpy/pandas.

- **Headless `.xlsx` runs** -- `--set`/`--get` by defined name, batches from JSON, a Python `Book` API ([above](#run-an-excel-workbook-as-a-function)).

- **Check against Excel** -- `gridcalc book.xlsx --check` lists the formulas whose results differ from the values Excel saved in the file.

- **xlsx interop** via OpenXLSX C++ -- read every sheet's formulas + values; export with cached values.

- **Linear, mixed-integer & quadratic programming** built in via HiGHS -- `:opt max B4 vars A4:A5 st D4:D6` solves from cells in the sheet, with shadow prices, infeasibility diagnosis, and RHS sweeps. Models persist in the workbook.

- **Optimization models over sheet data, as in SolverStudio** -- named ranges and tables become model data for a PuLP, Pyomo, GMPL, MiniZinc or CP-SAT model, which solves and writes its results back to the sheet. Runs on the built-in HiGHS, or the PuLP, Pyomo, GLPK, MiniZinc and CP-SAT solvers, in a confined process ([guide](docs/guide/models.md)).

- **An agent panel** in both apps -- `:ask build a loan schedule` has a model from OpenRouter, OpenAI, Anthropic or your own server edit the open workbook, or write and run an optimization model. It can also run an agent you already have, such as Claude Code or opencode, over ACP. One undo takes back a turn ([guide](docs/guide/ask.md)).

- **An MCP server for AI agents** -- `gridcalc-mcp` lets Claude Code and other clients read, calculate, solve and, with `--write`, edit workbooks, or with `--app` the one open in the desktop app. An edit based on an out-of-date read is refused ([guide](docs/guide/mcp.md)).

- **Goal-seek** -- `:goal B10 = 100 by A1` adjusts a variable so a formula hits a target value.

- **Vim-style command line** (`:w`, `:e`, `:q`, `/search`, `y/p`, visual selection, undo), with **system-clipboard copy/paste** -- yank pushes values as TSV, paste pulls TSV in from other apps.

- **A desktop app as well as a terminal one** -- the same engine behind a mouse-driven grid with menus, a Ctrl-K command palette, and solver results painted onto the sheet. Most `:` commands are a [shared registry](src/gridcalc/commands.py) both frontends dispatch, so they behave identically in each.

## Install

```sh
pip install gridcalc            # core: zero third-party runtime deps
pip install 'gridcalc[extras]'  # adds numpy, pandas, pygments, openai, anthropic
pip install 'gridcalc[web]'     # adds the desktop window (gridcalc-web)
pip install 'gridcalc[pulp]'    # runs models under the PuLP library and its solvers
pip install 'gridcalc[pyomo]'   # runs models written with Pyomo
pip install 'gridcalc[ortools]' # runs constraint models written with OR-Tools CP-SAT
```

Or with [uv](https://docs.astral.sh/uv/): `uv tool install 'gridcalc[extras]'`.

The **core** install has **zero third-party runtime dependencies on Linux and macOS** -- the full Excel function library (465 functions: statistical distributions, financial functions, `LINEST`/`TREND` regression, ...) works on stdlib alone. Details in the [install guide](https://shakfu.github.io/gridcalc/install/).

## A taste

Cells hold a number, a label (any non-`=`-prefixed string), or a formula (prefixed with `=`):

```text
        A          B          C
1  Revenue   Cost       Margin
2  1000      600        =(A2-B2)/A2*100      <- formula
3  1200      700        =(A3-B3)/A3*100
4  Total     =SUM(B2:B3) =AVG(C2:C3)
```

Press `:` for the command line -- `:w` saves, `:o` opens, `:q` quits, `v` selects, `u` undoes, `/` searches. The [quick tour](https://shakfu.github.io/gridcalc/tour/) covers the rest, and the [command reference](https://shakfu.github.io/gridcalc/reference/commands/) lists every command.

Try the shipped examples:

```sh
gridcalc example_excel.json          # sales report, named ranges, IF/MATCH
gridcalc example_excel.xlsx          # the same workbook saved as xlsx
gridcalc example_hybrid.json         # progressive tax via py.* + aggregations
gridcalc example.json                # PYTHON: numpy/pandas, list-comprehensions
gridcalc example_multisheet.json     # 3-sheet budget, cross-sheet formulas
gridcalc example_lp.json             # LP/MIP demo -- type :opt to solve
gridcalc example_goal.json           # goal-seek demo -- :goal B1 = 11 by A1
gridcalc example_crosstab.json      # SolverStudio-style model -- :showmodel, then :solve
gridcalc example_minizinc_transport.json  # MiniZinc on COIN-BC; depot names with spaces as enum members
gridcalc example_minizinc_sudoku.json     # MiniZinc constraint programming on Gecode -- :solve fills the grid
gridcalc example_minizinc_roster.json     # MiniZinc shift roster: availability, caps, no back-to-back shifts
gridcalc example_loan.xlsx           # loan model -- run it headless with --set/--get
```

## Scripting it

Any operation flag turns the same command line into a batch run that never opens a window -- so the solver is reachable from cron, a Makefile, or CI:

```sh
gridcalc plan.json --solve                       # run the workbook's saved model
gridcalc plan.json --solve --sens                # ... with shadow prices
gridcalc plan.json --sweep 'D5 6:24 9'           # parametric right-hand side
gridcalc book.json --goal 'B10 = 100 by A1'      # goal seek
gridcalc book.json --eval '=SUM(A1:A10)'         # evaluate a formula
gridcalc book.xlsx --set Rate=0.04 --get Payment  # inputs and outputs by name
gridcalc book.xlsx --convert book.json           # format conversion
```

Results go to stdout as JSON with a documented schema, and the exit code separates "the answer is no" (`2` -- infeasible, unbounded, did not converge) from "the job is broken" (`1`). Nothing is written back unless you pass `--apply`. Full reference: <https://shakfu.github.io/gridcalc/reference/cli/>

## Documentation

| Topic | |
|---|---|
| Install, extras, source builds | <https://shakfu.github.io/gridcalc/install/> |
| Quick tour | <https://shakfu.github.io/gridcalc/tour/> |
| Desktop app (web frontend) | <https://shakfu.github.io/gridcalc/desktop/> |
| Formulas, functions, named ranges | <https://shakfu.github.io/gridcalc/guide/formulas/> |
| Ask an agent (panel, providers, ACP) | <https://shakfu.github.io/gridcalc/guide/ask/> |
| AI agents (MCP server) | <https://shakfu.github.io/gridcalc/guide/mcp/> |
| Optimization (LP/MIP/QP, sensitivity, sweeps) | <https://shakfu.github.io/gridcalc/guide/optimization/> |
| Headless CLI (named inputs/outputs, solve, goal, sweep, eval, convert) | <https://shakfu.github.io/gridcalc/reference/cli/> |
| File format | <https://shakfu.github.io/gridcalc/reference/file-format/> |
| Python API | <https://shakfu.github.io/gridcalc/reference/api/> |
| Security: what a workbook's code can do | <https://shakfu.github.io/gridcalc/guide/security/> |
| Development and design notes | [`docs/dev/`](docs/dev/) |

The pages are built from [`docs/`](docs/) with MkDocs; `make docs-serve` previews them locally.

## Development

```sh
make build      # rebuild the C++ extensions (_core, _opt)
make test       # unit tests
make qa         # lint + typecheck + test + format (Python and TypeScript)
make web-build  # compile the desktop app's React client
make docs       # build the documentation site
make wheel      # cpXX-cpXX wheel for current Python
```

The full target list is in the [development guide](docs/dev/development.md), and `make help` prints it.

## Prior Art

Terminal spreadsheets:

- [sc-im](https://github.com/andmarti1424/sc-im): A ncurses spreadsheet program for terminal

- [sheets](https://github.com/maaslalani/sheets): A terminal based spreadsheet tool

- [rustxl](https://rustxl.com): A fast, keyboard-driven spreadsheet with vim-style navigation and Excel-compatible formulas.

Engines that calculate an xlsx file without Excel. formulas, pycel and GridCraft were measured against gridcalc on 279 workbooks, for agreement with Excel and for named-input runs: [`docs/dev/comparison.md`](docs/dev/comparison.md).

- [formulas](https://github.com/vinci1it2000/formulas) (Python): `ExcelModel().loads(f).finish().compile(inputs, outputs)` returns a callable over the workbook. Defined names work as inputs and outputs, written `'[book.xlsx]'!NAME`.

- [pycel](https://github.com/dgorissen/pycel) (Python): `ExcelCompiler.set_value` and `evaluate` take cell addresses only. A defined name must be resolved through `excel.defined_names` first. pycel 1.0b30 needs Python 3.11 or older and openpyxl 3.0.

- GridCraft (closed source, Rust): a desktop app and `gridcraft-cli`, with a JSON command interface and an MCP server. `formulas.evaluate` reads a name; `cell.set` does not resolve one and writes the active cell instead.

- [IronCalc](https://github.com/ironcalc/IronCalc) (Rust): 266 of the 279 corpus workbooks are its tests; pycel's fixtures are the rest. Not run as an engine.

- [xlcalculator](https://github.com/bradbase/xlcalculator) and [koala](https://github.com/vallettea/koala) (Python): set/evaluate APIs like pycel's. Not tested.

- [SpreadsheetGear](https://www.spreadsheetgear.com/), [Aspose.Cells](https://products.aspose.com/cells/) and [GcExcel](https://developer.mescius.com/document-solutions/dot-net-excel-api) (commercial, .NET and Java): headless calculation that resolves `Names["X"]`. The caller writes the input/output contract.

- [Excel Services](https://learn.microsoft.com/en-us/sharepoint/dev/general-development/excel-services-rest-api) (SharePoint) published named cells as parameters of a REST API. The [Microsoft Graph Excel API](https://learn.microsoft.com/en-us/graph/api/resources/workbooknameditem?view=graph-rest-1.0) reads and writes named items, but calculates in Excel itself.

- [Coherent Spark](https://www.coherent.global/) (commercial): runs a workbook as a web API, with named ranges as its inputs and outputs.

- [HyperFormula](https://github.com/handsontable/hyperformula) (JavaScript): a headless engine with named expressions. It does not read xlsx files.

- [LibreOffice](https://api.libreoffice.org/) headless, through the UNO API: opens and recalculates xlsx files, one stateful office process per run.

## License

MIT
