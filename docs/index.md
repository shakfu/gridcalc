# gridcalc

gridcalc is a spreadsheet you can script, test and optimize. It reads and writes Excel workbooks, runs them from the command line or Python with no Excel installed, and solves optimization models written against sheet data. One engine drives a terminal app, a desktop app and a headless CLI.

What sets it apart:

- **Excel-compatible.** 465 Excel functions, dynamic arrays, tables and structured references, and Excel's 16384 x 1048576 grid. On 282 test workbooks, 99.6% of formula cells match the values Excel saved; read that as an upper bound for unseen files ([details](reference/cli.md)).

- **A workbook as a function.** Set inputs and read outputs by defined name, from the CLI or the Python `Book` API. A batch writes only the inputs that change between cases, so each case costs one incremental recalculation.

- **Optimization in the sheet.** `:opt` solves LP, MIP and QP models built from cell formulas, as Excel's Solver does, with shadow prices, sweeps and infeasibility diagnosis. Cross-tab models, as in [SolverStudio](https://solverstudio.org), run PuLP, Pyomo, GMPL, MiniZinc or CP-SAT text over named ranges and tables and write the results back to the sheet.

- **Built for AI agents too.** Ask a model to build a sheet or an optimization model from a panel in either app ([guide](guide/ask.md)), or give Claude Code and other clients the engine as an MCP server ([guide](guide/mcp.md)). gridcalc calculates and solves; the model writes the formulas.

- **Python when formulas are not enough.** A workbook can use strict Excel formulas, Excel plus Python calls, or Python expressions with numpy and pandas, and can carry its own Python module.

- **Safe to open.** A workbook's code -- a code block, Python formulas or a solver model -- runs only after you approve it. A model runs in a separate process with time and memory limits, no network access, and no file writes outside a private temporary directory.

- **Two frontends, one engine.** A vim-style terminal app, and a desktop app with menus, a command palette and a model editor. Most commands are one implementation that both dispatch.

- **No third-party runtime dependencies in the core** on Linux and macOS. The HiGHS solver and the xlsx reader are compiled in.

Inspired by Serge Zaitsev's [kalk](https://github.com/zserge/kalk).

![The terminal app: a sales report with IF/MATCH formulas, named ranges, and two spilled array results](media/terminal-large.png)

*The terminal app over `example_excel.json`. The [quick tour](tour.md) walks through it.*

![The desktop app: the Optimize dialog reporting an optimal solve with shadow prices and RHS ranging](media/webview.png)

*The [desktop app](desktop.md) solving `example_lp.json` -- the solution is written to the sheet behind the dialog.*

```sh
pip install gridcalc
gridcalc budget.json        # terminal
gridcalc-web budget.json    # desktop window  (needs the [web] extra)
```

## What it gives you

- **Excel-compatible formulas** (`=IF(A1>=B1, A1*0.05, 0)`) and arrays (`=SUM(A1:A10 * B1:B10)`) without leaving the terminal.

- **Multi-sheet workbooks** with cross-sheet refs (`=Sheet2!A1`) and a proper dep graph.

- **Three formula modes** per file: strict Excel, Excel-plus-`py.*`, or full Python `eval` with numpy/pandas.

- **Headless `.xlsx` runs** -- `--set`/`--get` by defined name, and batches from JSON ([reference](reference/cli.md#named-inputs-and-outputs)).

- **Check against Excel** -- `gridcalc book.xlsx --check` lists the formulas whose results differ from the values Excel saved in the file ([reference](reference/cli.md#checking-against-excel)).

- **xlsx interop** via OpenXLSX C++ -- read every sheet's formulas and values; export with cached values.

- **Linear, mixed-integer and quadratic programming** built in via HiGHS -- `:opt max B4 vars A4:A5 st D4:D6` solves from cells in the sheet, with shadow prices, infeasibility diagnosis, and RHS sweeps. Models persist in the workbook.

- **Optimization models over sheet data, as in SolverStudio** -- named ranges and tables become model data for a PuLP, Pyomo, GMPL, MiniZinc or CP-SAT model, which solves and writes its results back to the sheet. Runs on the built-in HiGHS, or the PuLP, Pyomo, GLPK, MiniZinc and CP-SAT solvers, in a confined process ([guide](guide/models.md)).

- **An agent panel** in both apps -- `:ask build a loan schedule` has a model from OpenRouter, OpenAI, Anthropic or your own server edit the open workbook, or write and run an optimization model. It can also run an agent you already have, such as Claude Code or opencode, over ACP. One undo takes back a turn ([guide](guide/ask.md)).

- **An MCP server for AI agents** -- `gridcalc-mcp` lets Claude Code and other clients read, calculate, solve and, with `--write`, edit workbooks, or with `--app` the one open in the desktop app. An edit based on an out-of-date read is refused ([guide](guide/mcp.md)).

- **Goal seek** -- `:goal B10 = 100 by A1` adjusts a variable so a formula hits a target value.

- **Vim-style command line** (`:w`, `:e`, `:q`, `/search`, `y/p`, visual selection, undo), with **system-clipboard copy/paste** -- yank pushes values as TSV, paste pulls TSV in from other apps.

- **A desktop app as well as a terminal one** -- the same engine behind a mouse-driven grid with menus, a Ctrl-K command palette, and solver results painted onto the sheet. Most `:` commands are a [shared registry](https://github.com/shakfu/gridcalc/blob/main/src/gridcalc/commands.py) both frontends dispatch, so they behave identically in each.

## Where to start

| If you want to | Read |
|---|---|
| Get it installed | [Install](install.md) |
| See what using it feels like | [Quick tour](tour.md) |
| Use the mouse-driven desktop window | [Desktop app](desktop.md) |
| Write formulas | [Formulas](guide/formulas.md), [Formula modes](guide/modes.md) |
| Ask an AI model to edit the open workbook | [Ask an agent](guide/ask.md) |
| Let an AI agent use a workbook | [AI agents (MCP)](guide/mcp.md) |
| Solve an LP, MIP, or QP from the sheet | [Optimization](guide/optimization.md) |
| Look up a `:` command | [Command reference](reference/commands.md) |
| Drive the engine from Python | [Python API](reference/api/index.md) |
| Know what a workbook's code can do | [Security](guide/security.md) |
| Build gridcalc, or know why it is built this way | [Developer notes](https://github.com/shakfu/gridcalc/tree/main/docs/dev) |

## Try the examples

The repository ships workbooks covering each mode and feature:

```sh
gridcalc example_excel.json          # sales report, named ranges, IF/MATCH
gridcalc example_excel.xlsx          # the same workbook saved as xlsx
gridcalc example_hybrid.json         # progressive tax via py.* + aggregations
gridcalc example.json                # PYTHON: numpy/pandas, list comprehensions
gridcalc example_multisheet.json     # 3-sheet budget, cross-sheet formulas
gridcalc example_lp.json             # LP/MIP demo -- type :opt to solve
gridcalc example_goal.json           # goal-seek demo -- :goal B1 = 11 by A1
gridcalc example_crosstab.json      # SolverStudio-style model -- :showmodel, then :solve
gridcalc example_minizinc_transport.json  # MiniZinc on COIN-BC; depot names with spaces as enum members
gridcalc example_minizinc_sudoku.json     # MiniZinc constraint programming on Gecode -- :solve fills the grid
gridcalc example_minizinc_roster.json     # MiniZinc shift roster: availability, caps, no back-to-back shifts
```

## Prior art

- [sc-im](https://github.com/andmarti1424/sc-im): an ncurses spreadsheet program for the terminal.

- [sheets](https://github.com/maaslalani/sheets): a terminal-based spreadsheet tool.

- [rustxl](https://rustxl.com): a fast, keyboard-driven spreadsheet with vim-style navigation and Excel-compatible formulas.

## License

MIT.
