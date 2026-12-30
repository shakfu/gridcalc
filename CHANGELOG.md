# Changelog

## [Unreleased]

### Added

- **Agents can see formatting, change it in one call, and rename, delete and move sheets.** They were told to keep a sheet's own style but had no way to read it. `read_cells` takes `styles`, `run_command` takes a list of `commands`, and `edit_sheet` is new.

### Fixed

- **An agent could write to the wrong sheet of the open workbook.** A cell named without a sheet was on the active one, and switching tabs does not change the revision an edit is checked against. With several sheets, an edit must now name its sheet. This over counting a tab switch as a change, which would refuse edits that are still right.

- **A rate limit or one long result ended the agent's turn.** It now waits as long as the provider asks, up to two minutes, or retries for about one minute where it was 15 seconds. A result too long for the model's context is replaced by a request to ask for less.

- **An agent with Read access could call the workbook's Python functions.** `evaluate` now refuses `py.` calls unless access is Edit.

- **An edit refused over a changed name, format or model listed "0 cells changed".** It now says what kind of change it was.

- **The documentation matches the code again.** The Python API page's example called a method that does not exist, and the function coverage page missed about 70 functions and listed limits since removed. Tests now run the Python examples and compare the function list with the evaluator.

### Changed

- **Agents read a large open workbook faster**, from the workbook itself over a copy.

- **macOS release wheels build in one job per architecture.** One job took 37-49 minutes for all 12.

## [0.17.0]

### Added

- **`gridcalc-mcp`, a Model Context Protocol server for AI agents.** Tools read, explain, evaluate, run what-if cases, solve, goal-seek and compare an `.xlsx` with Excel's saved results; `--write` adds editing. Every result carries a hash of the file, and an edit must name the hash it is based on: if the file changed since, the edit is refused and the changed cells are listed. This over tracking what each client has read, because MCP 2026-07-28 forbids inferring state from the connection. It serves that revision and the `initialize`-based ones before it, on the standard library alone. Files outside `--root` are refused, and workbook Python needs `--trust`. `edit_model` writes a sheet's optimization model with its data items, and `run_model` runs it; `--models` allows that without trusting other workbook Python, since models run in a sandboxed process. Guide: `docs/guide/mcp.md`.

  ```sh
  claude mcp add gridcalc -- gridcalc-mcp --write
  ```

- **An agent can work on the workbook open in the desktop app.** `gridcalc-mcp --app` connects it, unsaved changes included, once **Agent access** in the toolbar is set to Read or Edit. Each agent edit is one undo step, its cells are outlined, and only the user can save. Reads and solves use a copy, so a long model does not block the grid. The app shows each new model text and asks before the agent runs it. It listens on a private socket over a localhost port, which other users and web pages could reach. macOS and Linux only. Guide: `docs/guide/mcp.md`; design: `docs/dev/live-workbook.md`.

  ```sh
  claude mcp add gridcalc-app -- gridcalc-mcp --app
  ```

- **An agent panel in both apps: ask an AI model to edit the open workbook or to write and run a model.** `:ask` in the terminal; **Data > Ask an Agent** in the desktop app. It uses OpenRouter, OpenAI, Anthropic or a local OpenAI-compatible server, chosen in the panel or with `:provider <name> [model]`. gridcalc remembers the provider and each one's model for later sessions; the config sets the first. Model names are suggested from the provider's own list. The agent has gridcalc's tools and no others, so text in a workbook cannot make it read files or run commands. It cannot save, one undo takes back a turn, and each new model text is shown before it runs. The `agent_*` settings are read from the user config only, since they decide who receives the workbook's text. OpenAI and Anthropic need their packages, now part of `[extras]`, over a fallback to chat completions, which lack function calling or prompt caching there. Guide: `docs/guide/ask.md`; design and model comparison: `docs/dev/builtin-agent.md`.

- **The agent panel can run an agent you already have, such as Claude Code or opencode**, over the Agent Client Protocol. It gets gridcalc's tools for the open workbook with no MCP setup. It also keeps its own, such as a shell, which gridcalc cannot limit; the panel says so, and shows any request the agent makes. macOS and Linux only. Guide: `docs/guide/ask.md`.

  ```toml
  agent_provider = "acp"
  agent_command  = "opencode acp"
  ```

- **`:colwidth` fits columns to their contents**, or sets them to a number of characters. It sets the widths of the desktop app and `.xlsx`; the terminal keeps its single `:width`. A title over empty cells does not count, since it runs on over them. Agents have it too, and are now told to format a sheet they build and to keep inputs out of formulas.

- **`:opt` models can use `SUMPRODUCT`**, in the objective, constraints and helper cells: `=SUMPRODUCT($A$1:$C$1,A5:C5)<=40`. It was refused, though most Excel Solver sheets are written with it. Text in a range counts as 0, as in Excel. A product of variables is quadratic, so it is allowed in the objective only.

- **`--check` compares a workbook's results with the values Excel saved in it.** It lists each formula that differs, counts those that differ only because they read one, and exits 2 if there are any. Volatile formulas are held at Excel's value over skipping everything that reads them, so a model built on `TODAY()` is still checked. A file whose saved values may be placeholders is refused, since comparing with them would report false differences. So is one gridcalc saved, since its values are gridcalc's own. `--tolerance` sets the relative difference allowed. See `docs/reference/cli.md`.

  ```sh
  gridcalc book.xlsx --check
  ```

### Fixed

- **An `:opt` model whose cells are separated by spaces no longer loses all but the first.** `st E8 E9` applied `E8` only and reported the result as optimal, because text after a reference was ignored. Spaces now separate cells as commas do, so saved models written that way solve correctly. Other text after a reference is refused.

- **Terminal prompts no longer answer themselves while `:solve` runs.** The main loop's 250 ms redraw timeout stayed set inside prompts, which took it for a key: "Unsaved changes. Quit anyway?" read as no, and messages closed at once.

- **`IF`, `IFS`, `IFERROR` and `IFNA` paired arrays of different shapes by position, and `SWITCH` and `CHOOSE` failed on them.** `=IF({TRUE;FALSE},{1,2},{7,8})` gave a column of 1 and 8; it is now a 2x2 grid, broadcast as the operators do. `CHOOSE` takes an array index. The idioms that let `VLOOKUP` read a column to the left now work; they gave `#VALUE!` and `#N/A`:

  ```
  =VLOOKUP(x, CHOOSE({1,2}, B:B, A:A), 2, FALSE)
  =VLOOKUP(x, IF({1,0}, B:B, A:A), 2, FALSE)
  ```

- **`LINEST`, `LOGEST`, `REGEXEXTRACT` and `TEXTSPLIT` returned arrays of the wrong shape or content.** `LINEST` and `LOGEST` with `const` FALSE left out the intercept column; it is now 0 for `LINEST` and 1 for `LOGEST`, with a standard error of `#N/A`. `REGEXEXTRACT` with mode 1 spilled its matches down instead of across. `TEXTSPLIT` filled short rows with an empty string; the default is now `#N/A`. A formula written for the old shape, such as `INDEX(REGEXEXTRACT(...,1),2,1)`, needs its row and column swapped.

- **`LINEST`, `LOGEST`, `TREND` and `GROWTH` misread `const` and `stats`.** The text `"FALSE"` counted as TRUE, a blank cell as TRUE for `const`, and other text as TRUE. Text now converts as in other logical arguments, a blank cell is FALSE, a range is its first cell, and an omitted argument keeps its default. An array of `const` values gives `TREND` and `GROWTH` one result per value, and `LINEST` and `LOGEST` their first coefficient per value.

- **A sheet model failed with an unrelated error when a data item had the name of something in PuLP.** `from pulp import *` replaced an item named `value` with PuLP's function, and reading it gave `'function' object is not subscriptable`. With `from math import *`, an item named `e` was read as 2.718 with no error. Both are now reported as model problems before a run.

- **Undoing a sheet deletion or other whole-workbook change left later model edits in place.** The snapshot held every sheet's cells but not its model.

- **`FORMULATEXT` of a range gave one cell.** It now gives one result per cell.

- **`TEXTBEFORE` and `TEXTAFTER` misread blank and omitted arguments.** A blank cell as `if_not_found` gave `#N/A`; it is now an empty string, and any fallback is returned as text. An omitted `instance` (`TEXTAFTER(A1,"-",,1)`) gave `#VALUE!`; it is now 1.

- **Excel refused an `.xlsx` saved from a workbook with a filter on its second or a later sheet.** The `<autoFilter>` element was copied with its `xr:uid` attribute, whose namespace the written sheet did not declare. A filter or table that refers to a colour or format entry (`dxfId`) had the same effect, since gridcalc writes no such entries; filtering and sorting by colour, and a table's own cell formats, are now dropped on save. Opening and saving such a file in gridcalc repairs it.

- **An `.xlsx` gridcalc saved named Excel as its application and a stranger as its author.** Both came from the OpenXLSX template. The application is now `gridcalc`. The author and creation date are those of the `.xlsx` that was opened, and are left out otherwise; a JSON file does not keep them.

- **Saving overwrote a change another program made to the file.** The terminal and desktop apps now ask first when the file is not the one they last loaded or saved. They compare a hash of its bytes over its modification time, which a sync tool can change without changing the contents. This includes a workbook opened under a new name whose file was created in the meantime.

## [0.16.0]

### Added

- **Formula entry assistance in both frontends.** Typing a function, defined name, table or sheet name lists the matches; a sheet is quoted when its name needs it, and typing after an opening `'` completes one. Inside a structured reference it lists the table's columns and items (`#All`, `#This Row`, ...), escaped as Excel writes them; a bare `[@` reads the table holding the edited cell. The code block's functions are listed too, as `py.name` in HYBRID mode, as of the last recalculation; inside a call, the signature shows with the argument being typed marked. Tab completes. The terminal app shows this on the bottom line; the desktop app shows a list under the editor, moved up or left to stay inside the view, where Up and Down select and Enter still commits. Signatures are read from the functions themselves, so a parameter has gridcalc's name, not Excel's, and a function that takes any number of arguments shows `...`. Tab still commits when the token is already a defined name, a table name, a cell reference or `TRUE`/`FALSE`, so `=Rate` commits though `RATE` is a function. Tab on an ambiguous prefix such as `=S` no longer commits it.

- **Backend: `:model backend cpsat`, constraint programming with OR-Tools CP-SAT** (`gridcalc[ortools]`). The model is Python using `ortools.sat.python.cp_model`; data items are globals, and output items take variables from the one `CpSolver`'s solution. Whole numbers in cells reach the model as `int`, since CP-SAT constraints take integers only; fractional constraint data is refused with that reason. CP-SAT runs in the model process, so it starts no program and writes no file: `CpModel.export_to_file` is refused, as the audit hook cannot see a write from C++. The CPU limit is the timeout times the core count, since CP-SAT searches on every core.

- **Backend: `:model backend minizinc`, MiniZinc text run by the `minizinc` program**, which you install. Declared parameters get the data items, as JSON: a set of strings is an enum, so keys need not be identifiers, and a cross-tab is a 2D array over its index sets. Output items are filled from output variables by name. `% solver: cbc` picks the solver by id or tag; a path to a solver configuration is refused, since it names a program to start. MiniZinc stops 3 s before the timeout and its best solution is written, with status `Feasible`. `include` takes a library file by name only.

- **MiniZinc examples.** `example_minizinc_transport.json` (COIN-BC, enum keys with spaces), `example_minizinc_sudoku.json` (Gecode, constraint programming) and `example_minizinc_roster.json` (Gecode, a least-cost shift roster). A `% solver:` name no longer matches a GUI solver such as Gist, which shares Gecode's `cp` tag and would open a window.

- **GMPL and MiniZinc highlighting in the desktop model editor.** Keywords, built-ins, strings, numbers and both comment styles, from a token-level CodeMirror mode per language; there is no parse tree, so no folding. The trust prompt shows the code block and each sheet's model separately, each in its own language; it used to join them into one text highlighted as Python. The terminal prompt highlights only the Python parts, since Pygments has no GMPL or MiniZinc lexer. The frontend now depends directly on `@codemirror/language` (6.13.1, already installed through `codemirror`).
- **Headless cross-tab models: `gridcalc FILE --model`.** Runs the sheet's model with any backend and writes its output items, so `--set` and `--get` drive it by defined name. The flag is consent to run the model, so it needs no `--trust`; the model still runs in its restricted process, and the code block and PYTHON-mode formulas still need `--trust`. A solve that found no solution exits 2 with its status; a model that fails to run exits 1. `--timeout` caps the run. A separate flag rather than `--solve`, because a bare `--solve` already means the saved range model `default`. A list in `--inputs` runs the model once per case, each from the workbook as loaded, with `--workers` as for any batch. From Python: `Book.solve_model()` and `Book.solve_many()`.

### Fixed

- **`from numpy import _core` gave a model the real submodule.** When the facade lacked a name, CPython's `from` import fell back to `sys.modules[facade.__name__ + "." + name]`, so any submodule already imported escaped the facade. A facade no longer has a `__name__`.

- **A pulp model could not start a `cbc` on `PATH`.** PuLP starts it by its bare name, and the audit hook resolved that against the working directory, not `PATH`, so it refused the program. It showed once `cbc` was installed, as `brew install minizinc` does.

## [0.15.0]

### Highlights

- **Optimization models over sheet data, as in SolverStudio.** Named ranges and tables become model data. A model written in PuLP, Pyomo or GMPL solves and writes its results back to the sheet. Try `examples/example_crosstab.json`, PuLP's beer distribution problem; guide: `docs/guide/models.md`.

- **Four ways to run a model.** The builtin PuLP subset on HiGHS needs no install and also takes quadratic objectives. `gridcalc[pulp]` and `gridcalc[pyomo]` run those libraries with their solvers, Ipopt included. GMPL runs under `glpsol` from GLPK, which you install.

- **A model is code, and it is confined.** A file with a model raises the trust prompt. The model runs in a separate process with time, CPU and memory limits. An audit hook refuses file writes, processes and sockets; on macOS `sandbox-exec` enforces the same.

- **The desktop app opens in about 150 ms on macOS,** where it took about 20 s, and a cursor move takes 5-10 ms.

### Added

- **Data items: named ranges read as model data.** `:item costs Warehouses Bars`, or `:item costs[Warehouses, Bars]`, makes the range `costs` a dict keyed `(warehouse, bar)`. A one-row or one-column range with no index is a set; one cell is a value; one index gives a dict with plain keys. `missing=0` gives blank cells and unknown keys a default. `:items` lists items and their problems; `:unitem` removes one. Items are saved in JSON and xlsx, and checked on save.

- **Long-format data items from tables.** `:item cost table=Routes` reads a table's rows as `{(key, ...): value}`, with as many key columns as the table has: all but the last by default, or `keys=` and `value=`. `column=` gives one column's distinct values, for a set. `:table NAME` makes the selection a table, its first row the column names. Writes fill existing rows; a key with no row is refused.

- **Output items.** An item marked `output` is filled from the model variable bound to its name: `flow = LpVariable.dicts(...)` or `flow = m.x`, with no copy loop. Opt-in per item, so a variable that happens to share a name never writes cells. A missing key, or a variable left without a value by a failed solve, refuses the whole write. Assigning keys, `flow[w, b] = ...`, also works.

- **A model per sheet, and commands to run it.** `:model` edits it in `$EDITOR`. `:solve` runs it in the background, with its output on the status line; `:cancel` stops it. `:showmodel` colours data item cells and names the item under the cursor. Results are written as one undo step. If a data item changes while the model runs, nothing is written, since the solution answers the old data.

- **The PuLP subset.** `LpProblem`, `LpVariable` (with `.dicts`), `lpSum`, `value`, `LpStatus` and the constants, as PuLP 2 and 3 define them, solved by the bundled HiGHS. `pi` and `dj` follow PuLP's signs under its default solver, CBC. A quadratic objective is solved when convex (concave when maximising); PuLP itself has none, so such a model does not run under the pulp backend. A PuLP name outside the subset raises `PulpError` naming it. The constraint matrix is passed sparse: a 300 x 300 transport model (90,000 variables) solves in 0.5 s.

- **Backends: `:model backend pulp|pyomo|gmpl`.** `pulp` runs the PuLP library (`gridcalc[pulp]`, PuLP 2 or 3; PuLP 4 dropped `LpVariable.dicts`). `pyomo` runs Pyomo (`gridcalc[pyomo]`) with the solvers it starts, nonlinear ones included. `gmpl` runs GMPL text under `glpsol`: declared sets and params get the data items, and output items are filled by variable or objective name. GLPK is GPL-3, so gridcalc starts the installed program and neither bundles nor links it. GMPL `table` statements and `printf` to a file are refused.

- **Model editor, Show Model and Data Items in the desktop app.** Data > Model Editor opens a CodeMirror panel with Solve, Cancel, the backend, the model's problems and its output as it runs; a failed run puts the cursor on the failing line. Data > Show Model outlines and labels each data item, as SolverStudio does. Data > Data Items lists items, makes the selection or a table one, and goes to an item's range on any sheet.

- **Models and data items in xlsx.** They are stored in a custom XML part, as SolverStudio stores its models, and Excel keeps the part when it saves the file (checked with Excel 16.114 for Mac).

- **Confinement of model runs.** The model process has a wall clock (120 s), CPU and memory (2 GB) limits, and runs in its own process group, so a limit or a cancel also stops a solver it started. An audit hook refuses file writes, processes, sockets and native calls, including routes the static check misses, such as the real `open` reached through `print.__self__`. Backends that start a solver may write only in a private temporary directory and start only listed solver programs; network is denied to all. Linux and Windows have no OS layer, and Windows has no CPU or memory limit: `docs/guide/models.md` has the table.

### Fixed

- **The desktop app stalled for seconds at a time on macOS.** The grid's scroll canvas was the whole sheet, 23 million pixels tall, and WKWebView blocked a page loaded with it for about 8 s at a time: about 20 s before the first dialog, and 1-5 s for some cursor moves. The canvas now spans the used cells plus slack and grows as the cursor or scroll reaches its edge. Measurements: `docs/dev/web-canvas-height.md`.

- **Long text was clipped to its cell in the desktop app.** It now runs on over empty cells to its right, as in Excel and the terminal, up to the first cell with content or a merge. Numbers, and text with a fill, border, wrap or other alignment, keep to their cell. The desktop grid also received text cut at 64 characters; text now arrives whole.

### Changed

- **The desktop trust dialog highlights the code it asks about,** and says that a model runs in a separate, restricted process. An xlsx holding a model now raises the trust prompt, and does not load if it changed after approval.

- **`import gridcalc` takes 1.8 ms, from 22.** `gridcalc.__version__` is read on first use; `importlib.metadata` was most of the cost.

- **`Api.dims()` reports `used_rows` and `used_cols`** for the active sheet.

- **New dependencies.** The desktop client adds CodeMirror (`codemirror`, `@codemirror/lang-python`, `@codemirror/state`, `@codemirror/view`, `@codemirror/theme-one-dark`), pinned. Optional extras `pulp` and `pyomo`.

## [0.14.0]

### Highlights

- **Security.** A file changed after its trust prompt no longer loads. A `gridcalc.toml` in the working directory can no longer allow Python modules. Upgrade if you open workbooks from other people.

- **Speed.** A named-input case on an 18,033-formula model takes 41-44 ms, against 90-95 ms in 0.13.0. `run_many(..., workers=4)` brings it to 12 ms per case. Figures: `docs/dev/comparison.md`.

- **Excel agreement.** On the IronCalc and pycel test workbooks, 79,454 of 79,797 formula cells (99.6%) match Excel's saved values. On 2026-11-10 it was 78,942 of 79,661 (99.1%). Most fixes were probed in Excel 16.114.

- **New:** trim references (`A:.A`), sheet-scoped defined names, parallel `run_many`, renaming a table column from its header, and linked-workbook formulas that recalculate.

- **Results that change.** Check workbooks that depend on these:
  - `ISBLANK("")` is FALSE, and an empty-string cell loads as text.

  - Analysis ToolPak functions refuse a logical: `ERF(TRUE)` is `#VALUE!`. `ABS(TRUE)` now converts.

  - Text such as `"1,600"`, `"$5"` and `"(5)"` reads as a number in arithmetic.

  - A name such as `named1` is a name, not a cell reference.

  - A whole-column dynamic formula below row 1 is `#SPILL!`.

  - CONCAT and TEXTJOIN past 32767 characters are `#CALC!`.

### Added

- **`run_many` and `--inputs` run cases in parallel.** `Book.run_many(cases, outputs, workers=4)`, or `--workers 4` on the CLI, splits the cases across forked processes, each starting from the workbook as it is. On 400 cases of the 18,033-formula model, 4 workers took 4.9 s against 16.8 s for 1, and 8 took 4.3 s. Fork copies the in-memory workbook as is; reloading the file in each worker would lose `--set` values and cost a load per worker. Windows has no fork, so cases run in one process there, as they do when the workbook iterates.

- **A formula that reads another workbook recalculates from the values the xlsx cached for it.** Excel stores each linked sheet's referenced cells in `xl/externalLinks`, and opening a file without updating links reads those. gridcalc now does the same, so `=[1]Data!A1*B2` follows `B2`. Before, it kept the value Excel saved. A formula keeps that saved value when the cache cannot answer it: the sheet has no cached cells (`refreshError`), or it uses `INDIRECT` or `OFFSET`. JSON saves the cache, and an xlsx save in EXCEL mode writes the link parts back as read. JSON keeps no link parts, so `save_losses` warns before an xlsx save of a linked workbook loaded from JSON. On the 62 Excel-saved Sheetpedia files with links, 15,138 of 19,233 link formulas now recalculate, and 2 differ from Excel, both in `TEXT` minutes.

- **Editing a table's header cell renames the column, as in Excel.** Every formula and defined name that reads the column is rewritten, on any sheet, along with the calculated-column and totals formulas kept for xlsx save. Excel's naming rules apply: a blank header becomes `Column1`, a number becomes text, and a name already taken in any case takes a suffix on the column further right (`Qty`, `qty2`). A rename is one undo step. A formula typed into a header is left as it is. Loading a file renames nothing.

  PYTHON mode has no table syntax: `T[Qty]` is a Python subscript there, so a header edit renames nothing. `:mode python` is refused while a formula reads a table, and `:mode python convert` rewrites those references as the ranges they read now (`$B$2:$B$4`; `[@Qty]` as the relative `B2`) and switches. Refusal is the default because a range does not grow with its table. PYTHON mode has no references to other sheets, so the message counts the converted formulas that read one.

- **Trim references: `A:.A`, `A.:A` and `A.:.A`.** These are Excel's short form of `TRIMRANGE`. `:.` drops trailing blank rows and columns, `.:` leading ones, `.:.` both. They gave `#NAME?`. Excel's files store them as `_xlfn._TRO_TRAILING(A:A)`, `_TRO_LEADING` and `_TRO_ALL`. gridcalc reads and writes that form and shows the short one. Inserting rows or columns moves both ends.

- **A bare `[Qty]` reads the formula's own table**, as `[@Qty]` already did. A name with a character Excel requires escaping, such as `*` or `.`, still does not parse. Switching to EXCEL or HYBRID mode flags a bare column that names no table column, since `[x for x in xs]` now parses as one.

### Fixed

- **A file changed after its trust prompt no longer loads.** The prompt reads the file, then the load reads it again, so a file rewritten while the prompt waited ran code and PYTHON formulas nobody saw. Approval now carries a SHA-256 of the bytes shown, and the load refuses other bytes. A hash over the whole file covers the formulas as well as the code block; binding only the code would have left PYTHON formulas unchecked. A caller that builds its own `LoadPolicy` passes `digest=FileInfo.digest`; a policy without one checks nothing.

- **A `gridcalc.toml` in the working directory can no longer set `allowed_modules`.** It imported those modules into a new workbook, pandas whole. It is now read only from the user config, as `sandbox` and `editor` are.

- **The trust prompt says what approving a whole module allows.** It labelled pandas, scipy, sympy and the other modules handed over whole as "unrestricted", which does not say that approving one lets the file run any code (`pd.read_pickle`). All three prompts now say so under those modules.

- **An xlsx save no longer names another machine's folder.** OpenXLSX's template carries `absPath` `/Users/Troldal/Development/bin2c/`, and every gridcalc xlsx kept it. Excel resolves a relative link path against `absPath`, so a saved link pointed into that folder.

- **A time rounds to the precision its format shows, as in Excel.** `TEXT(8.493055555547471,"h"" hrs ""m"" mins""")` is 11:49:59.99999 and showed `11 hrs 49 mins`; Excel shows `11 hrs 50 mins`. Each field truncated the fraction of a second, so rounding never carried into minutes, hours or the date. `ss.0` to `ss.000` now show fractional seconds, which were printed as `.0`.

- **Array `IF`, `IFERROR` and `IFNA` take linear time.** Each element of the condition copied the whole branch array, so `SUM(IF(B1:B40000>3,B1:B40000,0))` took 3.7 s; it now takes 34 ms.

- **Binomial functions stay accurate at large trial counts.** `BINOM.DIST(5E8,1E9,0.5,TRUE)` was -1.79, and the CDF was already wrong at 2E6 trials (0.49998 for 0.50028). `_incbeta`'s continued fraction stops after 200 steps and needs about sqrt(n). The CDF now sums the shorter tail from k by the PMF ratio, O(sd) terms, and the PMF uses Loader's saddle-point form; the `lgamma` form lost 2e-6 relative at 1E9 trials. `BINOM.INV` steps from the normal quantile instead of summing from 0, so 2E9 trials no longer hangs. All three refuse 2^31-1 trials or more with `#NUM!`, as Excel does.

- **Text converts to a number as Excel converts it.** Arithmetic, `VALUE` and criteria now share one reading of text: `"1,600"`, `"$5"`, `"(5)"`, `"5%"` and `"(5%)"` are numbers. Hours may pass 23 (`"25:00"` is 1.0417), `TIMEVALUE` keeps only the fraction, and spaces around `/`, `-` and `:` are ignored. A date without a year is in the current year, unless its second number cannot be a day of that month: then it is a year, so `"1/40"` is 1940-01-01. An equality criterion that reads as a number also matches text with the same value, so `COUNTIF(r,"$0.05")` counts a text `"5%"`. Rules probed against Excel 16.114; the corpus gained 36 cells and lost none.

- **Undoing a table edit keeps the table's style.** It dropped the style, so a save after the undo wrote `TableStyleMedium2`.

- **`A1#` on a cell without a formula is `#REF!`, as in Excel.** It returned the cell's value. A formula's scalar result is still returned.

- **`INDEX` with a fractional index that truncates to 0 is `#VALUE!`.** `INDEX(A1:A3,0.4)` returned A1. A column index of 0.4 is `#VALUE!` only where 0 would select a row of several cells.

- **The Analysis ToolPak functions refuse a logical argument, as Excel does.** `ERF(TRUE)`, `EDATE(A1,TRUE)`, `GCD({TRUE,2})` and about 100 others are `#VALUE!`, while `ABS(TRUE)` and `SQRT("25")` now convert their argument; gridcalc had both the other way round. A ToolPak date function checks its first date's range before a later logical: `WEEKNUM(-1,TRUE)` is `#NUM!`. The set is Microsoft's ToolPak list, probed against Excel 16.114; `NETWORKDAYS.INTL` and `ACCRINT`'s `calc_method` take logicals.

- **Corpus fixes, each probed against Excel or read from IronCalc's saved values.** `HOUR`, `MINUTE` and `SECOND` round to the second (12:29:59.9996 is 12:30:00). `CHISQ.*` and `F.*` truncate degrees of freedom. `SWITCH` matches a blank only to 0, never `""` or FALSE, and takes an array subject per element. `MATCH` no longer matches FALSE to 0. A wildcard criterion matches text only, so `SUMIF(r,"12*",s)` skips the number 1213. `(-8)^(1/3)` is -2, an odd root, and `0^-1` is `#DIV/0!`. Also `ISNONTEXT` of an error, text `cumulative` arguments, the `TIME`, `EDATE` and `EOMONTH` ranges, `COMBINA(0,k)`, `CONFIDENCE.T`, `RANK.EQ`, `PROB`, `COVARIANCE`, `SMALL`/`LARGE` of a scalar, `SUBSTITUTE`'s instance, the hyperbolic functions at large arguments and `ROUND` with a huge negative digit count. The corpus gained 150 cells and lost none.

- **A `LET` or `LAMBDA` name bound to a reference stays a reference.** `LET(x,A1:A2,ISREF(x))` was FALSE and `LAMBDA(x,MAX(x))(K1)` over a text cell was `#VALUE!`; Excel gives TRUE and 0. The binding holds the reference, as `OFFSET`'s result already does, and is read on use; the range cache keeps repeated reads at their old cost.

- **More corpus fixes, probed against Excel 16.114.** An omitted aggregate argument is 0 (`MAX(,-1)` is 0, `COUNT(,1)` 2), and a direct error argument wins left to right. Unary plus changes nothing: `+TRUE` is TRUE. `TEXTSPLIT` takes an array of delimiters and refuses none; `TEXTBEFORE`/`TEXTAFTER` match an empty delimiter at the start or end. `NUMBERVALUE` drops spaces, tabs and line breaks anywhere, uses the first character of each separator, and refuses a group separator after the decimal one. `ADDRESS` quotes a sheet name as Excel does, `SORT` orders errors by `ERROR.TYPE`, `XMATCH` refuses a 2D array, `WRAPROWS` pads with an error, `SEQUENCE` defaults omitted arguments and refuses negative sizes, and `NOT(" TRUE ")` is `#VALUE!`. The corpus gained 50 cells and lost none.

- **Defined names can be scoped to a sheet, as in Excel.** A name read from xlsx with `localSheetId` belongs to its sheet: a formula there sees it in place of a workbook name of the same name, and `Data!Total` names Data's own from anywhere. Scoped names round-trip through xlsx and JSON (as `"Data!Total"` keys), follow a sheet rename, and go with a deleted sheet. `:name` defines workbook names and `:unname Data!Total` removes a scoped one. Before, every name was workbook-wide, so two sheets' `local` gave `#NAME?` and a sheet's name shadowed the workbook's everywhere. `localSheetId` counts chart sheets, which gridcalc does not keep, so it is read against the file's own sheet list.

- **A name such as `named1` or `AddressLine1` is a name, not a cell.** The lexer read any letters followed by digits as a reference, so `named1` was column NAMED, far past XFD, and read 0. A name defined as `Inputs!$B$6*2` lost its `*2` on load for a similar reason: the reference parser stopped after `$B$6` without checking the rest.

- **`T.TEST`, `DATE`, `ERF` and `XMATCH` follow Excel 16.114.** A paired `T.TEST` drops positions where either cell is not a number; it paired what was left of each range. `DATE` refuses a month of 32767 or more and reads a day outside 16 bits as 32767. `ERF(x, blank)` reads the blank as 0, and `ERF(x,)` is `#N/A`. `XMATCH` and `XLOOKUP` take match mode 3, a regular expression found anywhere in the cell. The corpus gained 29 cells and lost none.

- **`#CALC!` and `#SPILL!` values load with their type.** Excel saves both as `#VALUE!`. It names the real error in rich-value metadata (`vm`). gridcalc ignored the metadata, so `ERROR.TYPE` of a loaded cell gave 3. The loader and the corpus harness now read it. An xlsx save still writes `#VALUE!`: Excel 16.114 would not open a file holding `<v>#CALC!</v>`. The harness change exposed one more bug. `DROP` and `TAKE` with an empty result now give `#CALC!`, not `#VALUE!`.

- **An empty-string cell from xlsx is text, not blank.** Pasting `=""` as a value leaves an empty string. The loader dropped it. So `ISBLANK` was TRUE, and `MATCH("",r,0)` missed the cell. `ISBLANK("")` is now FALSE, as in Excel.

- **ToolPak functions check arguments in Excel's order.** Ten functions check their day-count basis first: YEARFRAC, DISC, INTRATE, PRICE, PRICEDISC, PRICEMAT, RECEIVED, YIELD, YIELDDISC and YIELDMAT. So `YEARFRAC(1/0,200,9)` is `#NUM!`. A first date out of range turns any later bad argument into `#NUM!`. Before, only a logical did. `WEEKNUM(-1,1/0)` is now `#NUM!`.

- **Lookups follow Excel 16.114 on blanks and unsorted data.** `MATCH(x,r,-1)` scans from the start. It stops at an equal value or at the first smaller one. It reads a blank `x` as 0. So `MATCH(2,{5,4,0,3,1},-1)` is 2; it took the last value >= 2. `XLOOKUP` and `XMATCH` rank a blank cell above every value in approximate and binary modes. A blank lookup value finds a blank cell, even past a whole column's used rows. `VLOOKUP` and `HLOOKUP` on a scalar table give `#N/A`, or `#VALUE!` for text.

- **Array formulas over whole columns count the unused rows.** gridcalc reads `B:B` over the used rows only. An array computed from it dropped the other rows. So `SUMPRODUCT((B:B="")*1)` counted only the used blanks, and `ROWS(B:B*1)` gave the used height. `MAX((B:B<>"")*ROW(B:B))`, the usual last-used-row formula, was `#N/A`. Such an array now records the value its unused rows hold. Common aggregates and lookups count those rows without building them. Other functions pad them, up to one column. Past that, they read the used rows only. Design: [docs/dev/whole-column-tails.md](https://github.com/shakfu/gridcalc/blob/main/docs/dev/whole-column-tails.md).

- **A trimmed whole-column array lines up with a full-height one.** `ROW(B:B)` has all 1048576 rows; `B:B<>""` has only the used ones. So `SUMPRODUCT(--(B:B<>""),ROW(B:B))` and `XLOOKUP(3,B:B,ROW(B:B))` gave `#VALUE!`. `SUM(IF(ROW(B:B)>2,B:B*2,0))` gave `#N/A`. Where the unused rows cannot matter, the full array is cut to the used rows. Elsewhere the trimmed one is padded.

- **A whole-column dynamic formula gives `#SPILL!` where Excel does.** `=B:B*1` covers 1048576 rows. Below row 1 it runs off the sheet. A value anywhere in its columns blocks it, as does another spill into them. It used to spill the used rows. Where it fits, it still spills only those. A whole-row result such as `=1:1*1` now spills all 16384 cells.

- **`TRIMRANGE` with a leading-only trim also cut the trailing rows.** It cut the range at the used extent before trimming. So `ROWS(TRIMRANGE(A:A,1))` gave the used height; Excel gives 1048576.

- **CONCAT and TEXTJOIN give `#CALC!` past 32767 characters**, as Excel 16.114 does. They returned the long text. `TEXTJOIN(",",FALSE,B:B)` counts too: it joins a million blanks.

- **Coupon functions match Excel at month-end maturities.** With basis 1, `COUPDAYS` steps back from maturity one period at a time, clamping the day. So `COUPDAYS(DATE(2024,4,1),DATE(2026,8,31),2,1)` is 182. It gave 184, the days from `COUPPCD` to `COUPNCD`. `DURATION` takes the days to the next coupon as E - A, as `PRICE` does. Under 30/360, a direct count differs at a month end. `ODDLPRICE` and `ODDLYIELD` count the odd period on maturity's schedule. For basis 0 they move both dates off a month end. The rules are IronCalc's ports of ExcelFinancialFunctions.

- **Smaller corpus fixes, probed against Excel 16.114.** The corpus gained 122 cells and lost none.
  - `MULTINOMIAL` refuses a logical or non-numeric text, typed or read from a cell.

  - `SMALL` and `LARGE` skip a logical or text read from a cell.

  - A trailing `~` in a wildcard pattern is dropped.

  - `BASE(0,2,0)` is "", and `BASE(0,2)` is still "0".

  - A blank weekend cell in `NETWORKDAYS.INTL` or `WORKDAY.INTL` is `#NUM!`. An omitted weekend is Saturday-Sunday.

  - `RATE` refuses a guess of -1 or less with `#VALUE!`.

  - `TEXT` takes a date code in any section: `TEXT(0,"#;-#;m")` is "1".

  - `TEXT` refuses fractional elapsed seconds on a negative value.

  - `"23:59."` reads as h:mm.

  - `LOGEST` returns a row, as `LINEST` does.

  - `CONCATENATE` intersects a range in a legacy formula.

  - `CHAR` and `CODE` use Windows Excel's cp1252 for codes 128-159, so `CHAR(128)` is the euro sign. Mac Excel uses Mac Roman.

### Changed

- **A recalc of the same dirty cells reuses its evaluation order.** Finding the cells to recalculate and ordering them took 32-38 ms of a 90-95 ms case on the 18,033-formula named-input model; a case now takes 63 ms. A sweep or a repeated edit of one input dirties the same cells each time. Any change to the dependency graph discards the cached orders. Measurements: `docs/dev/261110-perf.md`.

- **A formula costs about 0.9 us less to recalculate.** A named-input case on the same model fell from 57 to 41 ms. The largest part, about 9 ms, was an import run on every stored result. The rest comes from skipping work for float operands, scalar results and cell reads while no volatile formula runs.

## [0.13.0]

### Added

- **Iterative calculation.** A workbook that sets Excel's `iterate` option computes its circular references instead of giving `#CIRC!`. `:iterate on`, `:iterate off` or `:iterate COUNT [DELTA]` sets it, in either view and with undo. The limits are read from the xlsx `calcPr` and saved to xlsx and JSON (`"iterate": {"count": 100, "delta": 0.001}`). gridcalc follows Excel's rules as measured: one row-major sweep over every cell in or reading a cycle, a single stop for all cycles, a new round of sweeps on every recalc, and a start from each cell's current value (on load, the one Excel saved). On a fixture recalculated by Excel, all 24 formulas match exactly. On the 11 Sheetpedia files that set the option, agreement rose from 798 to 1,216 of 1,281 cells. Measurements: `docs/dev/iteration.md`. Sweeping by dependency order would converge in fewer sweeps but give different digits from Excel's.

- **`SUBTOTAL` and `AGGREGATE` skip hidden rows.** `SUBTOTAL` 1-11 skip the rows a filter hid, and 101-111 every hidden row; `AGGREGATE` options 1, 3, 5 and 7 skip every hidden row. Hidden rows are read from xlsx and written back with the sheet's filter, so Excel reads gridcalc's save the same way; JSON keeps them as `hidden_rows` and `filtered_rows`. xlsx does not say which hidden rows a filter hid. As measured in Excel, a row counts as filtered when it is under a filter with a criterion; a filter with none, as a table has by default, does not filter (`docs/dev/hidden-rows.md`). IronCalc's `tables.xlsx` went from 173 to 211 of 212 cells. Neither view hides the rows, and no command hides one.

- **`scripts/sheetpedia_sample.py`, `scripts/excel_resave.py` and `scripts/excel_gaps.py`** repeat the untuned-workbook run: draw a seeded sample, have Excel for Mac recalculate and save it, and group gridcalc's root mismatches by cause (`docs/dev/remaining-gaps.md`).

### Fixed

- **`IF` with no false branch gives FALSE, not 0.** `IF(c,x,)`, with the branch present but empty, stays 0. `SMALL(IF(A2:A9=x,ROW(A2:A9)))` depends on this: `SMALL` skips FALSE but ranked the zeros, so it gave 0.

- **Dates before 1900-03-01 format as Excel shows them.** Excel counts a 1900-02-29, so serial 1 is a Sunday; `TEXT(4,"ddd")` gave Thu for Excel's Wed. Serial 60 shows as 29-Feb-1900 and serial 0 as 00-Jan-1900. A format previously showed both as plain numbers, which also gave `TEXT(0.25,"hh")` `#VALUE!`, since every time without a date is on day 0.

- **An exact `VLOOKUP`, `HLOOKUP` or `MATCH` of a blank cell is `#N/A`.** It matched the first blank cell in the range. Whether Excel matches a blank against 0 is untested; gridcalc still does not.

  With the two fixes above, these add about 680 cells on 306 untuned Sheetpedia workbooks and 50 on the IronCalc and pycel corpus, with no file worse (`docs/dev/comparison.md`).

- **A legacy array formula keeps to the range it was entered over.** Excel saves a Ctrl+Shift+Enter formula as `t="array"` with a `ref` and no dynamic-array flag (`cm`). gridcalc spilled its full result, so a one-cell `INDEX(A1:F1,,MAX(..))` gave `#SPILL!` and `stats.xlsx`'s `LINEST` over three cells spilled past them. Now the result fills the range as in Excel: a single value or a one-row or one-column array repeats, and cells past the array are `#N/A`. The range survives xlsx and JSON saves; editing the formula makes it dynamic.

- **A formula that reads another workbook keeps Excel's saved value.** That was true only of one that did not parse; `VLOOKUP(B1,'[2]Data'!A1:B9,2)` parses, so it ran against a sheet gridcalc does not have and gave `#N/A` or `#REF!`. Reading the link caches in `xl/externalLinks` would let local edits recalculate; that is in TODO. On the Sheetpedia sample this adds 3,184 cells, of which about 2,066 are the link formulas themselves.

- **Date-time text converts to a number.** `"06/24/2022 12:38"+0` and `"5-February-2024"*1` gave `#VALUE!`; a date or a time alone already converted. A date followed by a time, and a day, full month name and year with dashes, now read as Excel reads them. On the Sheetpedia sample this adds 821 cells.

- **A crafted array range no longer exhausts memory at load.** The cells an array formula covers were listed one by one from its `ref`, so `A1:XFD1048576` meant 1.7e10 entries. A file now lists at most 2^20; past that, the formula gives `#NUM!`.

- **Element-wise comparison and division over arrays are 1.7x faster.** A comparison rounded both operands to 15 digits by formatting them as text; two floats further apart than 2e-14 relative now compare directly, with the same answer. Arithmetic on logicals takes the fast path numbers already had. Measured on `AGGREGATE(15,6,ROW(..)/(B2:B10000=x)/..)`: 66 ms to 38 ms per formula.

- **`scripts/excel_corpus.py` misread saved times.** openpyxl reads a `[h]:mm` value as a `timedelta`, which never compared equal, and rounds every date and time to the millisecond, which the 1e-9 tolerance rejected. Date and time values now compare within half a millisecond.

## [0.12.0]

### Added

- **Run a workbook as a function of its defined names.** `--set NAME=VALUE` writes an input, `--get NAME` reads an output, and `--inputs cases.json` runs a list of cases, each from the workbook as loaded. `gridcalc.book.Book` is the same from Python. Targets may also be cells, ranges or `Name#` for a spill. Values are JSON, and text inputs are never read as formulas, so an input cannot inject one. A batch writes only the cells that change from one case to the next, so a case costs one recalculation: 111 ms against 212 ms per case on 20,000 formulas. A name defined as a formula is evaluated without writing a scratch cell or recalculating, 9.5 ms against 177 ms. An output named with `--get` that holds an error exits 2, as an `INFEASIBLE` solve does. Without that, a model that broke would report `#REF!` as data and exit 0. Schema: `docs/reference/cli.md`.

  ```sh
  gridcalc examples/example_loan.xlsx --set Rate=0.04 --set Years=15 --get Payment
  ```

  `examples/example_loan.xlsx` (from `example_loan.json` by `--convert`) is the README's model; `tests/test_book.py` runs the README's examples against it.

- **`ENCODEURL`.** It was listed with the out-of-scope web functions, but it only encodes text. Only letters, digits and `-_.~` stay as they are, as in Excel. A result past 32,766 characters is `#VALUE!`.

- **`ODDFYIELD` and `ODDLYIELD`.** They gave `#NAME?` in 28 cells of IronCalc's `PRICE_YIELD.xlsx`.

- **`scripts/engine_diff.py`** scores gridcalc and a second engine against Excel's saved values, cell by cell. The second engine is any CLI that accepts `gridcraft-cli`'s `run --cmd` interface. The first run, against GridCraft 0.5.0, found the fixes below (`docs/dev/excel-corpus.md`).

- **`scripts/engine_compare.py` and `scripts/named_io_bench.py`** score gridcalc, GridCraft, pycel and formulas against Excel and time named-input runs (`docs/dev/comparison.md`). Each engine runs under `scripts/proc_guard.py`, which kills its process group past 2 GB or the time limit. An uncapped pycel run exhausted memory and forced a reboot; a time limit alone does not stop that, and killing `uv run` left its Python running.

- **A financial model checked against Excel's own values.** `tests/xlsx/date_model_excel.xlsx` has 2,201 formulas over dates, debt and cash flows, recalculated and saved by Excel for Mac. gridcalc matches all but `XIRR`, 7e-9 off. `scripts/build_date_model.py --excel` rebuilds it.

### Fixed

- **A whole-column read in a workbook with a cell in the last row hit the 30 s recalc limit.** That cell sets the used extent to row 1048576, so `B:B` read a million positions, each resolving its sheet by name. IronCalc's `INDIRECT.xlsx` took 30-36 s and scored 5 of 104 cells when it stopped; it now takes 1.7 s and scores 104. A range over `TRIM_CELLS` now reads only the cells its sheet stores. A per-sheet extent was the alternative; it would not help a sheet that itself uses the last row.

- **About 1,000 more cells match Excel's saved values.** On the 279 IronCalc and pycel test workbooks, agreement rose from 97.7% to 99.0% of 79,598 cells, and no file lost a match (`docs/dev/excel-corpus.md`). Each fix has a test in `tests/test_compat_*.py`, with Excel's saved value as the expected one.
  - Financial: domain checks in `PMT`, `IPMT`, `PPMT`, `NOMINAL` and `EFFECT`; a fractional `per` and type-1 payments in `IPMT`/`PPMT`; `CUMPRINC` and `CUMIPMT` round their start and end periods. `PRICE` discounts by (E - A)/E, which differs from DSC/E for bases 2 and 3. `TBILLEQ` past 182 days uses Excel's quadratic. `IRR` and `XIRR` fall back to bisection when Newton misses a negative root. `MIRR` accepts rates at or below -1. `XNPV` and `XIRR` validate their dates. `DB` and `DDB` take a fractional life or period.

  - Math and engineering: `GCD` and `LCM` reject text and logicals in ranges. The radix conversions had wrong limits: `DEC2OCT` used 8^9, `DEC2HEX` 16^9. `CONVERT` gains prefixed square, cubic and other units. `IMCONJUGATE` keeps a `j` suffix. `MROUND` with an omitted argument is `#N/A`.

  - Statistics: `LINEST`, `TREND`, `LOGEST` and `GROWTH` drop a collinear or constant regressor, as Excel documents, instead of giving `#NUM!`. `T.DIST` truncates its degrees of freedom and computes tails without cancellation. The inverse distributions solve to full precision; they stopped once p was within 1e-12, which leaves a tail quantile far from exact.

  - `COUNT` skips an error argument, and `COUNTA` counts errors and `=""`. Two tests asserted the opposite, against Excel's saved values in `COUNT.xlsx`; they are corrected.

  - Dates: `DAYS360` follows the end-of-February rule; `DAYS` drops the time part first. Two-digit years 30-99 are 19xx, as in Excel; Python's `%y` read 30-68 as 20xx. `WORKDAY` and `NETWORKDAYS` validate their holidays. `DATE` below 0 is `#NUM!`. `DATEVALUE` accepts a time part and `29-Feb-1900`.

  - Database functions: a plain text criterion matches as a prefix, as Excel does (`b` matches `balpha`). A numeric header matches its displayed text. `DPRODUCT` of no match is 0.

  - Lookup and reference: `XLOOKUP` and `XMATCH` match modes -1 and 1 compare across types in Excel's order (numbers, text, FALSE, TRUE); search modes 2 and -2 binary-search as Excel does. An approximate lookup of a blank matches 0. `INDIRECT` reads relative R1C1 offsets with wrap-around, and whole rows and columns. `ROW` and `COLUMN` pass an argument's error through.

  - Text: `TEXTBEFORE` and `TEXTAFTER` handle `match_end`, negative instances and `if_not_found` as Excel does. `TEXT` reads a last section holding `@` as the text section, and drops a comma after a digit placeholder.

  - `SLN` with a life of 0 is `#DIV/0!`; it was `#NUM!`.

- **`INDEX` of a whole row spills across, not down.** `INDEX({1,2;3,4},2,0)` returned a one-dimensional array, which spills as a column. Where cells below were filled, an array formula over a row gave `#SPILL!`.

- **`INDEX` matches Excel on bad arguments.** A negative row or column is `#VALUE!`; it was `#REF!`. The fourth argument, `area_num`, is accepted: 1 selects the only area, any other value is `#REF!`.

- **`COMPLEX` with a blank or `""` suffix uses `"i"`, as in Excel.** It gave `#VALUE!`. In IronCalc's `COMPLEXs.xlsx` that error reached 581 cells through the `IM*` functions.

## [0.11.0]

### Security

- **Formulas built to hang or crash a load are stopped.** No trust prompt guards EXCEL or HYBRID formulas. An xlsx could crash gridcalc through Python's recursion limit: 5000 nested parentheses, or a 1000-term sum. Nested `MAKEARRAY` lambdas could hang it. Formulas now have Excel's limits: 8192 characters and 64 nesting levels. Each refusal gives a reason. A long `+` chain no longer recurses. A recalc stops after 30 s (`RECALC_TIME_LIMIT`). Formulas it did not finish show `#CALC!` with the reason. A time limit is needed beside the array cap: one formula can be slow with only small arrays. Runaway `LAMBDA` recursion gives `#NUM!`. A function lifted over a column and a row is capped at 1M cells. `WORKDAY` and `NETWORKDAYS` stop at 9999-12-31. PYTHON mode is unchanged.

- **Methods that write a file are refused.** `ndarray.tofile` and `ndarray.dump`, the pandas `to_*` writers, and `savefig` are attributes of values, which no facade covers. pandas `eval` and `query` evaluate their string argument. The validator now refuses these attribute names in formulas and code blocks. pandas still writes through string dispatch, as in `df.apply("to_csv", path_or_buf=...)`, so `pandas` stays unrestricted at the trust prompt.

- **`csv` is a facade.** The module object exposed `csv.types`, and with it `types.CodeType`. `field_size_limit` and the dialect registry are excluded, since they change process-wide state that gridcalc's own CSV import reads.

### Added

- **Python 3.15.** CI tests it, and per-version wheels are built for cp314 and cp315. Before, 3.14 users got the cp312-abi3 wheel, which CI tested only on 3.12. `decimal.SPEC_VERSION` joins the `decimal` facade. Tab completion no longer calls `os.path.commonprefix`, deprecated in 3.15. Windows is excluded on 3.15: `windows-curses` 2.4.2 has no cp315 wheel and no sdist, so the install fails.

- **Excel tables and structured references.** `Sales[Qty]`, `Sales[[#This Row],[Qty]]`, `[@Qty]`, `Sales[#All]`, `[#Headers]`, `[#Totals]` and column ranges evaluate. An xlsx load reads each sheet's tables, and a save writes them back with their filters and sort state. JSON keeps them. Inserting or deleting rows and columns moves a table; undo restores it. In the survey of 2,000 real files, 42,182 cells used them and gave `#NAME?`.

  A reference resolves to a plain range for the formula's own cell before dependencies are taken. A whole-table dependency was the simpler option, but a calculated column reading `[#This Row]` would then depend on itself: 40,308 cells showed `#CIRC!`. A header edit does not rename its column, so a save writes the stored names; writing the header text instead broke every formula naming the old column.

- **`AGGREGATE`**, all 19 functions and 8 options. The options that skip hidden rows act as their non-hidden forms, since gridcalc has no hidden rows.

- **Frozen panes cross xlsx and JSON, per sheet.** They were one setting for the whole workbook and were not saved. Excel freezes each sheet on its own, so the setting moved to the sheet.

### Fixed

- **Arrays of different shapes broadcast, as in Excel.** `={1;2;3}*{2,3}` is a 3x2 grid, `A1:A3+{10}` adds 10 to each, and a position past the smaller array is `#N/A` ([Exceljet](https://exceljet.net/glossary/broadcasting)). The operators gave `#VALUE!`; function lifting already followed this rule.

- **`ROW` and `COLUMN` of a range return an array.** `ROW(A1:A5)` was 1, so `SMALL(IF(...,ROW(A1:A5)),k)`, a common lookup idiom, gave the wrong row.

- **`COUNTIFS`, `SUMIFS` and the other `*IFS` take an array criterion.** `COUNTIFS(A:A,{1;2})` counts each; it gave 0. A lambda result of one element is now that element in `BYROW`, `MAP` and the others, so `BYROW(x,LAMBDA(r,COUNTIFS(A:A,r)))` works. A larger one is `#CALC!`.

- **`CHOOSE` and `IF` return references.** `SUM(CHOOSE(1,A1):A5)` and `ROWS(IF(x,A1:A3,B1:B5))` work, as in Excel.

- **Distribution functions refuse what Excel refuses.** `BINOM.INV` takes p and alpha strictly inside (0, 1), and `NEGBINOM.DIST` p below 1, although Microsoft's help says [0, 1]. Text as `cumulative` is `#VALUE!`; a negative `x` is `#NUM!` before truncation. Values are from IronCalc's `BINOM.xlsx`, saved by Excel.

- **A formula reading a range through a one-value parameter saves as a dynamic array.** `=SUM(IF(WEEKDAY(A1:A7)=2,1))` was saved without the flag, so Excel and a reload would intersect it to one cell.

- **Loading is faster.** A load ran two full recalcs; it runs one. `INDEX` no longer marks its cell volatile, so its formulas no longer recalculate on every edit; its reads lie inside its first argument, which is a static dependency. Date parsing in criteria is cached: `strptime` took 19 s of a 24 s load. Timed alone, three of the slowest survey files went from 48, 26 and 14 s to 3.9, 5.4 and 7.9 s.

- **An xlsx save and reload changes nothing in 2,000 real workbooks.** Before, 208 of them changed (`docs/dev/excel-corpus.md`, survey section). The causes:
  - A number format on a cell showing text, a logical or an error was dropped. `=IFERROR(x," ")` lost its `0.00`.

  - A name into another workbook (`[1]Data!$A$1`) or onto a missing sheet was dropped. It is kept now as a formula name.

  - Explicit black on a font with no colour of its own read as a change of colour.

  - An array formula with no saved value lost its style. OpenXLSX returns no value for it, so the reader skipped the cell.

  - `singleAccounting` and `doubleAccounting` underlines read as none. The vendored OpenXLSX is patched (`THIRD-PARTY-NOTICES.md`).

- **The range operator takes any two references.** `A1:INDEX(A:A,4)`, `INDEX(...):INDEX(...)` and `A2:OFFSET(A1,6,0)` gave a syntax error, in about 100 cells of the survey. `INDEX` now returns a reference wherever one is read, as in Excel. A side that cannot be a reference, as in `"a":A1`, is still a syntax error.

- **A deleted reference keeps its sheet.** `=SUM(Data!#REF!)` was a syntax error; it is `#REF!`, as in Excel. The survey found about 2,100 such cells.

- **A formula into another workbook shows the value Excel saved.** gridcalc cannot open `[1]Data!A1`. The cell gave `#NAME?`; it now shows the saved value, and JSON keeps it.

- **`POISSON.DIST` and the gamma functions converge at large arguments.** `POISSON.DIST(1E6,1E6,TRUE)` was 0.659; Excel gives 0.500. The incomplete-gamma loops stopped at 200 and 1000 terms, and near x = a they need about 20*sqrt(a). The exponent `-x + a*log(x) - lgamma(a)` also lost 9 digits to cancellation, so large a now uses Stirling's series.

- **A number with a positive exponent in an xlsx read as its mantissa.** OpenXLSX took `<v>1E+16</v>` for an integer and read 1, as it checked only for `.` and `E-`. Excel writes any number past 1E+15 that way. The vendored copy is patched (`THIRD-PARTY-NOTICES.md`).

- **Functions match Excel's answers in its saved test workbooks.** Each was a mismatch in the corpus run (`docs/dev/excel-corpus.md`).
  - `ROMAN` writes the concise forms 1 to 4; TRUE is 0 and FALSE is 4. It was classic only. Ported from LibreOffice.

  - `FLOOR` with significance 0 is `#DIV/0!` for a non-zero number. A tiny significance gives the number, or `#NUM!` once the quotient overflows. `.MATH` takes any non-zero `mode` as set and snaps the quotient at 15 digits, so `FLOOR.MATH(7.1,0.1)` is 7.1.

  - Arguments fail left to right: `FLOOR("",1/0)` is `#VALUE!` from its `""`, not `#DIV/0!`.

  - Criteria: an error criterion matches that error only, not its text, and so does `"<>#N/A"`. `"TRUE"` matches the logical only. A blank criterion cell means 0. `"<>"` counts an `=""` result, and `">"` with no operand matches nothing.

  - `ACCRINT` follows Excel's per-period day counts for every basis, and `calc_method` FALSE before the first interest date is negative. Ported from IronCalc, credited in `THIRD-PARTY-NOTICES.md`. `ACCRINT` and `ACCRINTM` refuse a rate or par of 0 or below.

  - `TEXT`: `General` fits 11 characters (`1.23457E+11`, `-2.5E-09`). Elapsed-time codes (`[h]:mm:ss`) work. `mmmmm` is the month's initial. A date code over a serial with no date, or one mixing digit placeholders (`mm###`), is `#VALUE!`. A blank formats as 0.

  - Time text follows Excel's limits: `"23:99"` is 24:39 but `"24:99"` stays text, and `"59:9999.0"` is minutes and seconds. `VALUE` of a blank is 0 and of a logical `#VALUE!`.

- **Legacy formulas use implicit intersection, as in Excel.** An xlsx formula saved without the dynamic-array flag reads a range in a one-value position as the one cell on its row or column, Excel's `@`. `=SIN(I:I)` in row 40 is `SIN(I40)`; gridcalc spilled the column. A range passed whole (`SUM(A1:A5)`) is unchanged, and so is an argument of `SUMPRODUCT`, `INDEX` and other array-typed functions. The import marks these cells, JSON keeps the mark, and editing the formula clears it. Export now flags a one-cell formula that evaluates arrays, such as `=SUM(A1:A3*2)`, as a dynamic array, as Excel 365 does. Without the flag, Excel would read it as legacy. `examples/example_excel.xlsx` is regenerated to match.

- **Date and time text reads as a number.** `=SIN("2024-01-10")` and `="10:30"*24` gave `#VALUE!`. Text in a format `COUNTIF` criteria already read converts to its serial, as in Excel.

- **48 Excel functions work.** A corpus of Excel-saved test workbooks found them missing (`docs/dev/excel-corpus.md`). They gave `#NAME?`.
  - Maths: `COT`, `CSC`, `SEC`, `COTH`, `CSCH`, `SECH`, `ACOT`, `ACOTH`, `SQRTPI`, `FACTDOUBLE`, `SERIESSUM`, `GAUSS`, `ERF.PRECISE`, `ERFC.PRECISE`, `CEILING.PRECISE`, `ISO.CEILING`, `FLOOR.PRECISE`.

  - Matrices: `MMULT`, `MDETERM`, `MINVERSE`, `MUNIT`.

  - Statistics: `BINOM.DIST.RANGE`, `PERCENTRANK.INC`, `PERCENTRANK.EXC`, `VARA`, `VARPA`, `STDEVA`, `STDEVPA`.

  - Finance: `FVSCHEDULE`, `ODDFPRICE`, `ODDLPRICE`.

  - Engineering: `BESSELJ`, `BESSELY`, `BESSELI`, `BESSELK`. They use the approximations Excel's values show, so `BESSELJ(0,0)` is 1.00000000283141.

  - Text: `REGEXTEST`, `REGEXEXTRACT`, `REGEXREPLACE`, `VALUETOTEXT`, `ARRAYTOTEXT`, `HYPERLINK` (its text only).

  - Reference: `SUBTOTAL`, `SORTBY`, `TRIMRANGE`, `CELL` (address, col, row, contents, type), `SINGLE` (Excel's `@`), `ANCHORARRAY`, `ISOMITTED`.

  A `LAMBDA` call may now leave out trailing arguments, as in Excel; `ISOMITTED` reports them. The import reads Excel's optional-parameter prefix `_xlop.`. An array whose first element is blank shows 0, not an error.

- **`CHISQ.TEST` on a table uses `(rows-1)(cols-1)` degrees of freedom.** It used `n-1` for every shape. A 3x2 table got the wrong p-value. Ranges of different shapes give `#N/A`, as Microsoft documents.

- **`ACCRINT` basis 1 sums quasi-coupon periods.** It used `YEARFRAC`, which matches Microsoft's formula for the other bases only. The periods are anchored at `first_interest` *(inference)*. `accrint-*` in `docs/dev/excel-check.md` checks this.

- **`SHEET` and `SHEETS` work.** They gave `#NAME?`. `SHEET` takes a reference, a sheet name or nothing. `SHEETS` counts the sheets a 3D reference spans, or all of them.

- **`INDIRECT` works.** It gave `#NAME?`. Its cell recalculates on every edit, as in Excel. It returns a reference, so `=SUM(INDIRECT("A1:A"&B1))` works. R1C1 text works with `a1` FALSE.

- **A volatile formula read stale values.** `OFFSET` and `INDIRECT` read cells the dependency graph cannot see. Recalculation could run the reader before the cell it read. After an edit, `=OFFSET(A1,1,0)` showed `A2`'s previous value. While a volatile formula runs, a read of a pending cell now runs that cell first. Reading a cell still being computed gives `#CIRC!`.

- **Defined names holding a constant, a formula or a `LAMBDA` work.** xlsx import dropped every name that was not a rectangle. A formula using one, such as `=A1*TaxRate`, gave `#NAME?`. These names now import, export and save to JSON as `"=..."`. `:name rate =0.2` defines one. A named `LAMBDA` can call itself. A name using `OFFSET` or `RAND` makes its readers volatile. A name defined in terms of itself gives `#CIRC!`. gridcalc's names are workbook-wide, so a sheet-local formula name imports only when its name is unique.

- **xlsx shared and array formulas import as formulas.** OpenXLSX returns only their saved values, so each imported as a constant that never recalculated. Excel writes a filled-down column as shared formulas and every dynamic-array formula as an array formula, so this froze most formulas in a typical workbook. The import now reads both from the sheet XML. A shared formula's text, stored once, is shifted to each cell; an array formula sits on its top-left cell and spills over the rest of its range.

- **Functions newer than Excel 2007 round-trip through xlsx.** Excel stores them as `_xlfn.XLOOKUP(...)`, `_xlfn._xlws.FILTER(...)`, and LAMBDA parameters as `_xlpm.x`. The prefixes reached the parser, so every such formula gave `#NAME?`. The import now removes them outside quoted text, and export adds them back. Export tracks LET and LAMBDA scope, so a defined name that shares a parameter's name keeps no prefix. The function list is XlsxWriter's. Excel for Mac reads `SEQUENCE`, `SORT`, `FILTER`, `XLOOKUP` and `LET` from it correctly; the other names are not checked.

- **Dynamic arrays and `A1#` round-trip through xlsx.** Export wrote a spilling formula as a plain formula and left its spilled cells out. Excel would read such a formula as legacy and keep one value. Any formula with an array result is now written as a dynamic array: an array formula over its spill range, flagged by the `xl/metadata.xml` part Excel and XlsxWriter write. The spilled values are written too. Excel stores `A1#` as `_xlfn.ANCHORARRAY(A1)`. Import gave `#NAME?` for it, and export wrote `A1#` as typed; both now convert. The file layout follows XlsxWriter. Excel for Mac opens it without repair, spills `SEQUENCE` and `SORT`, and evaluates `A1#` (2026-10-21).

- **Seven functions match Excel's answers from the 2026-10-21 `excel-check.xlsx` run.** Each was a disagreement in that run (`docs/dev/excel-check.md`).
  - `"<>3"` criteria count text and blanks. Only a number equal to 3 is excluded, so a text "3" counts too.

  - `DCOUNT` gives 0 for an error in a matched row instead of propagating it. `DSUM` still propagates it, as Excel does.

  - `AND`, `OR` and `XOR` skip a typed text argument: `=AND("a",TRUE)` is `TRUE`, not `#VALUE!`. Typed `"TRUE"` and `"FALSE"` count as logicals.

  - `FREQUENCY` with unsorted bins counts each interval of the sorted bins, and reports it at the bin's own position.

  - `TEXT` with a code that has no digit placeholder returns the code: `=TEXT(3,1)` is `"1"`.

  - `YEARFRAC` basis 0 has its own end-of-February rules, distinct from `DAYS360`'s. Basis 1 uses 365 or 366 for dates up to a year apart, and averages year lengths only past that. All 20 `yf-*` cases agree.

  - A typed number keeps 15 significant digits: `12345678901234567` becomes `12345678901234500` when entered in the TUI or the web view, and so does a number literal in a formula. Values loaded from a file keep every digit.

- **Whole-column and whole-row references (`B:B`, `$A:$C`, `1:1`) work in EXCEL and HYBRID mode.** They gave `#NAME?`, so any xlsx formula such as `VLOOKUP(x,A:B,2,0)` failed on import. Copying, filling, shared formulas and inserting or deleting rows and columns shift them as in Excel; deleting every column of `C:C` gives `#REF!`. PYTHON mode leaves them alone, since `x[1:2]` and `lambda x:x` have the same shape.

- **Adding or renaming a sheet refuses a name Excel rejects.** `a/b`, `Q?`, names over 31 characters and `History` were accepted, so the workbook saved as JSON and failed only at xlsx export. A loaded file keeps its names; the export check still reports them.

- **Editing an imported label that looks like a number or formula keeps it text.** xlsx text such as `00123` or `=SUM(1,2)` was stored without the leading `"` that marks a label, so committing it unchanged in either editor turned it into a number or a formula. Import now adds the marker, as CSV import already did, and so does loading a JSON label saved with `"label": true`.

- **`TRUE`, `FALSE` and error codes are values, typed or imported.** In EXCEL and HYBRID mode a typed `TRUE` or `#N/A` was text, so `ISLOGICAL` and `ISNA` gave `FALSE`. xlsx booleans and errors imported as `=TRUE` and `=#N/A` formulas, so `ISFORMULA` gave `TRUE`, and export wrote them back as formulas. Both now hold a logical or error constant, and xlsx export writes them as boolean and error cells. A leading `"` keeps the text (`"TRUE`). A JSON file saved before this with a text cell `TRUE` now loads it as a logical. Goal seek and the solver refuse a constant as a variable.

- **3D references (`=SUM(Jan:Mar!B2)`) work in EXCEL and HYBRID mode.** They evaluated to `nan`. A reference covers every sheet from the first to the last by position, so moving a sheet into or out of the run changes the result, and moving one now recalculates. As in Excel, only the aggregates (`SUM`, `AVERAGE`, `COUNT`, `COUNTA`, `MAX`, `MIN`, `PRODUCT`, `STDEV*`, `VAR*`) accept one; elsewhere it is `#VALUE!`. Renaming an end rewrites the reference, and deleting an end moves it inward. Inserting rows on one sheet of the run does not shift it; Excel's rule there is unverified. An unquoted end that reads as a cell (`A1:Sheet2!B5`) stays a range, since Excel quotes such sheet names.

- **The web status bar says why the selected cell shows an error.** The TUI showed `Cell.err_msg` on its status line, but the web client never received it. `Api.stats` now returns it as `message` for a one-cell selection.

- **`ROWS` and `COLUMNS` take arrays; `ISFORMULA` takes ranges.** `ROWS` and `COLUMNS` accepted only a reference, so `=ROWS(FILTER(...))`, `=ROWS({1,2;3,4})` and `=ROWS(x)` over a `LET` array gave `#VALUE!`. `ISFORMULA` accepted one cell and ignored its sheet prefix: `=ISFORMULA(S2!A1)` checked the current sheet. It now gives one result per cell of a range. A plain reference passed to `ROWS`, `COLUMNS`, `ROW`, `COLUMN`, `ISREF` or `AREAS` is still not a dependency, since only its address matters. Any other argument now is, so `=ROWS(FILTER(C1:C4,C1:C4>15))` recalculates when `C1:C4` changes.

- **Criteria and database functions match Excel on three rules.** An equality criterion (`3`, `"3"`, `"=3"`) now also matches text that reads as that number; comparisons such as `">1"` still match only numbers. A `SUMIF` or `AVERAGEIF` sum range of another size is resized from its top-left cell to the criteria range's shape, as [Microsoft documents](https://support.microsoft.com/en-us/office/sumif-function-169b8c99-c05c-4483-a712-1697a653039b): `=SUMIF(C1:C4,">15",A1:A2)` sums over `A1:A4`, and editing `A4` recalculates it. The D-functions (`DSUM`, `DCOUNT`, ...) skip an error in a row the criteria do not match; one in a matched row's field still propagates. Only a literal sum range resizes, not one returned by `OFFSET` or `INDIRECT`.

- **Numbers convert to text as in Excel.** `&`, `CONCAT`, `TEXTJOIN` and the `IM*` functions used `%g`, so `=0.00001&""` gave `1e-05`; Excel gives `0.00001`. Numbers now convert with 15 significant digits as plain decimals, and in scientific form (`1E+20`, `1E-19`) when the plain text, sign excluded, would pass 20 characters. No exponent bound fits Excel: `1E-18` is plain but `1.2345E-15` is not. The 20-character rule fits all 19 cases checked in Excel and is not documented by Microsoft.

- **A blank argument reads as 0 or FALSE.** An empty cell or omitted argument reaching a number parameter gave `#VALUE!`: `=ROUND(2.5,)`, `=ROUND(2.5,Z9)`, `=LEFT("abc",)`, and `=ROUND(A1:A4,0)` over a range with a gap. It now reads as 0, or FALSE for a logical parameter, as in Excel. The conversion follows each parameter's type, so a text parameter still reads a blank as `""` and `=SUBSTITUTE("abc","b",)` stays `ac`. An optional parameter (`int | None`) still treats a blank as omitted. The `math` functions (`EXP`, `SIN`, ...) also convert numeric text now: `=EXP("2")` gave `#VALUE!`.

- **TUI `:o` opens xlsx and CSV files.** It parsed every file as JSON, and so did a file named at startup unless it ended in `.xlsx`. Both now use `loader.load_into`, which picks the reader by extension.

- **Load warnings and I/O errors are shown.** The TUI reports cells dropped beyond the grid and formulas imported as values, after `:o`, `:xlsx load` and at startup. The web client shows the `warnings` that `open_file` returns. Failed saves and exports, and `--convert`, now give the reason as well as the path.

- **A workbook with nothing to withhold opened formulas-only.** The web view loaded such a file under a formulas-only policy, so a PYTHON formula typed after opening a value-only PYTHON-mode file showed `#N/A`. A file with no code, no modules and no PYTHON formulas now loads trusted.

- **Deleting a sheet rewrites references to it as `#REF!`.** `=Sheet1!A2*2` kept its text, so adding a new `Sheet1` revived it. It now becomes `=#REF!*2`, as in Excel.

- **A deleted reference shows `#REF!` in PYTHON mode.** `eval` read `#REF!` as the start of a comment and the cell showed `#NAME?`.

- **Row and column edits missed sheet qualifiers in another case.** Inserting or deleting a row on `Sheet1` left `=sheet1!A3` unshifted, although it resolves to `Sheet1`.

### Changed

- **The grid is Excel's: 16384 columns by 1048576 rows.** It was 256 by 1024. xlsx import dropped cells past column `IV` or row 1024. Columns now run to `XFD`. A three-letter name with digits, such as `val1`, is now a cell reference, as in Excel. Loading a JSON name like `TAX1` warns. A range over 65536 cells is read only to the workbook's last used row and column. The dependency graph no longer lists a range's cells. `COUNTBLANK`, `COUNTIF`, `COUNTIFS` and `INDEX` still answer for the whole range. `=A:A` spills only the used rows (`docs/reference/limitations.md`). The extent is one per workbook, so equal-shaped ranges stay equal for `SUMPRODUCT(A:A,B:B)`.

  A header click selects a million rows. Formatting, blanking, copying, sorting, the web status bar and undo now visit only stored cells. A JSON sheet with far-apart cells saves as `{"A1": ...}`. As rows, one cell at `XFD1048576` would take 17 billion entries. Other sheets keep the rows form.

- **xlsx cell styles survive a load and save.** Saving dropped font face, size, colour and strikethrough. It also dropped the default font, solid fills, borders, alignment, wrapping, indent and rotation. Each cell now holds them as an `XStyle` (`cellstyle.py`), saved in JSON as `style`. OpenXLSX has no API for them, so gridcalc adds them to the styles part it writes. Theme colours load as the colour they show. A later theme change in Excel does not recolour them. A blank cell with only a fill or border is kept. Clearing a cell keeps its style. A spilled cell keeps its own. The web view draws them; the terminal view shows alignment only. No command sets them yet.

- **Excel number formats outside gridcalc's grammar are kept and displayed.** `"$"#,##0.00`, `#,##0;[Red](#,##0)`, `# ?/?` and `0.0,,"M"` loaded unformatted. They now keep their code and render through `numfmt.py`. It handles sections, conditions, `_` spacing, scaling commas, fractions and exponents. `TEXT` uses it too, so `[Red]` and `_)` no longer print literally. A `*` fill is dropped, since no column width is known.

- **Merged cells and row heights survive a load and save.** A row or column inserted inside a merge widens it; a deleted one narrows it, as in Excel. The web view draws a merge as one box. Neither view draws row heights.

- **`^` groups left to right in EXCEL mode.** `=2^3^2` is now 64, as in Excel, where it was 512. EXCEL-mode files with chained `^` recalculate to different values. HYBRID mode keeps right-to-left grouping, as Python's `**` does. PYTHON mode is unchanged, since Python itself evaluates its formulas. `-2^2` is still 4 in both modes: negation binds tighter than `^`, as in Excel.

- **An approximate lookup over data whose order changes the answer gives `#N/A` with a reason.** This applies to `MATCH` with `match_type` 1 or -1, and to `VLOOKUP`, `HLOOKUP` and `LOOKUP` with approximate match. Before, the scan stopped at the first value past the lookup: `=MATCH(3,{1,5,2})` gave 1, but `=MATCH(3,{5,1,4,2})` gave `#N/A`. Excel gives 2 for the second case, which is whatever its binary search lands on. Unsorted data whose values on the lookup's side all come first still answers, as Excel does. So `=MATCH(9.99E+307,A:A)` and `=LOOKUP(2,1/(cond),result)` keep working. A plain sortedness check would have broken both. The TUI status line, the web status bar and `--eval` show the reason, e.g. `MATCH: range is not sorted ascending around 3; use match_type 0 or XMATCH`. `IFNA` and `IFERROR` catch the error like any `#N/A`.

- **miniz, pugixml and nowide are vendored.** OpenXLSX fetched them from GitHub at configure time, so the sdist did not build offline, and their licences were not shipped. They live under `thirdparty/` at the versions OpenXLSX pins. The build now ignores system copies and refuses any other fetch. See `THIRD-PARTY-NOTICES.md`.

- **`scripts/excel_corpus.py` checks gridcalc against real workbooks.** It recalculates each `.xlsx` file and compares every formula cell with the value Excel saved, listing the mismatches whose inputs agree. See `docs/dev/excel-corpus.md`.

- **CI lints `scripts/`.** `make lint` already checked it and CI did not, so `scripts/release_notes.py` failed only locally.

- **CI build legs run the Python they name.** `uv` followed `.python-version`, so the 3.10 and 3.12 legs ran 3.14.

- **`make release` creates bare tags.** It created `v$version`, which the publish workflows, keyed on bare semver, did not match.

## [0.10.0]

### Security

- **A format template could read any attribute.** `str.format` and `str.format_map` follow the attributes and items named in the template, so `="{0.__globals__[os].environ[HOME]}".format(SUM)` read the environment in an approved PYTHON-mode workbook. The validator saw a string, not an attribute access. Both methods are now allowed only on a string literal whose fields are plain names or positions; a template built at run time is refused, and so are `attrgetter`, `methodcaller`, `vformat` and `get_field`. Use an f-string, which the validator can read. Refusing every `.format` was the alternative; it would break `"{:.2f}".format(x)`.

- **An approved `numpy` no longer reaches `os`.** A workbook was handed the module object, and a module object reaches every module it imported: `np.f2py.os` was `os`, `np.ctypeslib.ctypes` was `ctypes`, and the validator allows any attribute that is not a dunder. `numpy` and the stdlib modules on the safe list now reach a workbook as a facade holding their reviewed public names (`_module_names.py`). `np.array` and `np.linalg.solve` work as before; `np.f2py`, `np.lib`, `np.savetxt`, `np.load` and other unlisted names raise `AttributeError`. Refusing attributes named after blocked modules was the alternative; `np.f2py.f2py2e.argparse._os` defeats it. `module_facades = false` in the user config restores the whole module for workbooks that need unlisted names; a launch-directory config cannot set it.

- **`scipy` and `sympy` are no longer classed as safe.** Neither has a facade, so both are handed over whole, as `pandas` is. The trust prompt now labels such modules "Unrestricted" where it said "I/O". A submodule is classified by its own dotted name, so `numpy.ctypeslib` needs the separate unknown-module approval.

### Changed

- **Scalar formulas recalc 35-45% faster, and workbooks load 25-30% faster.** Bookkeeping cost more per formula than evaluation. Each formula scanned the sheet names to find its cell, ran three imports to refresh its dependencies, and passed about 10 type tests to store a float. The tokenizer rebuilt its operator table for every operator and tried the error-literal pattern at every token. These now run once per pass, once per module, or not at all. Arithmetic on two floats skips the array and coercion checks. At 100k `=X*2+1` formulas, full recalc drops from 1.44 s to 0.78 s and load from 3.12 s to 2.18 s. A C++ evaluator was the alternative: evaluation is 13-41% of a full recalc, so it could gain at most 1.7x. Measurements: `docs/dev/ironcalc.md`.

- **Criteria and exact lookups over a shared range stop rescanning it.** `SUMIF` formatted each element and the criterion to 15 digits for every comparison, and exact `MATCH` and `VLOOKUP` scanned the range once per formula. A range now keeps its rounded numbers and an index of first positions, as it already kept its numbers and first error. At 10k formulas over one 1000-cell range, `SUMIF` drops from 681 us to 69 us per formula and `VLOOKUP` from 70 us to 10 us. `XLOOKUP` and `XMATCH` use the index when searching first to last. The index is built on the second lookup: one lookup scans faster than it indexes.

## [0.9.0]

### Changed

- **Range formulas recalc 30-60x faster.** Each consumer of `A1:A1000` registered 1000 dependency edges, so 10k `=SUM(A1:A1000)` formulas built and walked 10^7 edges on every full recalc. A multi-cell range is now one graph node, shared by its consumers and dropped with the last one. The materialised range also memoizes its numeric elements and first error, which every consumer rescanned before. At 10k such formulas, full recalc drops from 8.3 s to 0.14 s and a root edit from 2.8 s to 0.1 s. Per-cell edges over an interval index were the alternative; one node per distinct range keeps the graph a plain DAG, and when every range is distinct it costs one extra node per range. Benchmark: `scripts/bench_recalc.py`, results in `docs/dev/ironcalc.md`.

- **Functions apply element-wise to arrays, as in Excel 365.** An array reaching a parameter that takes one value was passed whole: `=SIN(A1:A3)` gave `#VALUE!` and `=UPPER(A1:A3)` returned `"VEC[3X1]([...])"`. The function now runs per element and spills. Errors stay in their element, shapes broadcast, and a position past a shorter array is `#N/A`. This also lifts `SUMIF`/`COUNTIF` criteria, lookup values and `LARGE`'s `k`. Which parameters take one value is read from the library's type annotations; a hand-kept table over ~400 functions was the alternative, and would drift from the signatures.

- **Loading a workbook built its dependency graph twice.** Each written cell registered its edges, then the first recalc discarded them and rebuilt the graph whole. Cells now skip registration while the graph is unbuilt. Load of 10k range formulas halves.

### Fixed

- **Some formulas crashed `setcell` or exhausted memory.** `=FACT(45292)` and four other factorial-family functions return exact Python ints, and storing one past double range raised `OverflowError`. `=SEQUENCE(45292, 45416)` built 2 billion elements before any spill check, so opening a workbook holding it killed the process. A result past double range is now `#NUM!`, as in Excel. `SEQUENCE`, `RANDARRAY`, `MAKEARRAY`, `EXPAND`, `WRAPROWS` and `WRAPCOLS` return `#NUM!` past 2^20 cells. `REPT` past 32,767 characters and `FIXED`/`DOLLAR` past 127 decimals return `#VALUE!`. Found by `scripts/diff_ironcalc.py`.

- **`AND` and `OR` over a range were always TRUE.** They tested the Python truthiness of their arguments, and a range object is truthy: `=AND(A1:A3)` with a 0 in the range gave TRUE. Text in a cell counted as TRUE too. They now follow Excel: numbers and logicals count, text and blanks in cells are skipped, typed text is `#VALUE!`, and no logical value at all is `#VALUE!`. `XOR` and `NOT` likewise.

- **Text reaching a number parameter gave `#NUM!`.** `float("apple")` raises `ValueError`, which the evaluator reports as `#NUM!`; Excel gives `#VALUE!`. Text at a number or logical parameter now converts as Excel converts it (`=ROUND("3.1", 0)` is 3) or is `#VALUE!`. Typed text in `MAXA`, `MINA`, `AVERAGEA`, `SUMSQ`, `MULTINOMIAL`, `GCD` and `LCM` is `#VALUE!` rather than skipped.

- **Numbers reached some text functions as `"3.0"`.** `CLEAN`, `TEXTSPLIT`, `TEXTBEFORE`, `TEXTAFTER`, `UNICODE`, `DECIMAL`, `ARABIC` and the `HEX2DEC` family used `str()`, so `=HEX2DEC(3)` was `#NUM!`. They now format as Excel shows the number. `HEX2DEC` and its family also accepted a sign or `_`, which Python's `int()` parses; both are now `#NUM!`.

- **Array functions rejected a single value.** `HSTACK`, `VSTACK`, `UNIQUE`, `SORT`, `TOCOL`, `TOROW`, `TRANSPOSE`, `TAKE`, `DROP`, `EXPAND`, `CHOOSECOLS`, `CHOOSEROWS`, `FILTER`, `WRAPROWS` and `WRAPCOLS` gave `#VALUE!` for a scalar; Excel treats it as a 1x1 array. `FILTER` now also rejects an `include` of the wrong length or holding text, `SORT` a `sort_order` other than 1 or -1, and `TOCOL`/`TOROW` an `ignore` outside 0-3.

- **An empty array is `#CALC!`.** `=SEQUENCE(0.3)` stored a bare NaN. `#CALC!` is new; `FILTER` with no match and no `if_empty` gives it instead of `#N/A`, as Microsoft documents.

- **An unparseable formula stored a bare NaN.** A table reference such as `=SUM(Sales[Amount])` does not parse; the cell showed `ERROR` and its dependents computed with NaN. It is now `#NAME?`, with the parser's message in the status line.

- **Missing domain checks.** `GCD`/`LCM` accepted negatives, `HOUR`, `YEAR`, `WEEKDAY` and other date functions accepted negative serials, bitwise functions truncated fractions, `CHAR(0)` returned `"\x00"`, and `ADDRESS` took columns past 16,384. Each now returns Excel's error.

- **Smaller numeric fixes.** `PRODUCT` of no numbers is 0, not 1. `DOLLARDE`/`DOLLARFR` miscounted digits when `fraction` is a power of 10 (`DOLLARDE(1.5, 10)` gave 6). `FISHERINV` overflowed to `#NUM!` for large inputs. `T.INV.2T(1, n)` gave 1.4e-8, not 0. `NETWORKDAYS` and `WORKDAY` used the real calendar before March 1900, where Excel counts a 1900-02-29.

- **EXCEL and HYBRID formulas could call `Vec` and `math`.** PYTHON mode's namespace holds the class and the module, and the formula evaluator looked names up in it. `=VEC(A1:A10, 2)` crashed the spill code. Both are now `#NAME?`.

## [0.8.0]

### Security

- **CSV fields are data, never formulas.** A field starting with `=` loaded as a formula. The trust prompt skips CSV, and `load_workbook` opened it in PYTHON mode, so the field was `eval()`ed unasked from the CLI, the web view, `:csv load` and `:pd load`. It now loads as a label in every mode, so a CSV cannot run code or inject Excel formulas. Formulas were the alternative, as Excel reads them; gridcalc never writes them to CSV, so that only serves foreign files. A field starting with `"` keeps its quote, and a label such as `=total` now survives a CSV round trip. A CSV opened as a workbook starts in EXCEL mode, as xlsx does.

### Added

- **Empty arguments and array constants now parse.** `=IF(1,,2)` gives 0 and `=SUM(1,)` gives 1: an omitted argument is blank. `={1,2;3,4}` spills a 2x2 array; `,` separates columns and `;` rows. Only constants may appear inside the braces, as in Excel.

### Fixed

- **A blank cell inside a range read as 0.** With A1=5, A2 blank, A3=7, `AVERAGE(A1:A3)` gave 4, `MIN` 0, `PRODUCT` 0 and `COUNTBLANK` 0. Range materialisation wrote `0.0` for an empty cell, so no function could tell it from a zero. It now writes `None`, which the Excel functions already skip. Arithmetic over a range still reads a blank as 0.

- **Removing a spill anchor outside `setcell` left its spill cells behind.** Undo, redo, replicate, TUI backspace and visual delete, and the `:opt sens into!` report removed or replaced the anchor directly. The orphaned cells kept their values and fed other formulas. Each route now tears the spill down first.

- **Formulas saw a label's leading `"`.** The quote marks text as a label and is not part of its value, but references returned it: with A1 holding `"00123`, `=A1&"x"` gave `"00123x` and `=A1="00123"` gave FALSE. xlsx import stored text as-is, so a cell holding `"q` lost its quote on display and on export. `:sort` ordered `"b` before `a`. Every reader now takes the value the display shows.

- **A reference to a missing sheet read as 0, and sheet names matched case-sensitively.** `=Nope!A1` gave 0, and `=data!A1` gave 0 when the sheet is `Data`. Both now match Excel: a missing sheet gives `#REF!`, and a qualifier matches its sheet in any case. Sheet names must now differ by more than case, which xlsx already required. Renaming a sheet rewrites qualifiers in any case.

- **PYTHON-mode formulas were evaluated on the active sheet only.** Another sheet's formulas kept their saved values after load, and went stale after edits, until that sheet was active during a recalc. Every sheet is now evaluated.

- **A formula on another sheet kept reading a spill cell that had gone.** Overwriting a spill anchor recomputed consumers of the removed cells on the anchor's sheet only.

- **Copying a formula so a reference left the grid wrote an invalid reference.** `=A1` pasted one row up became `=A0`, and `=ZZ5` shifted right became `=[A5`. It now becomes `#REF!`, as in Excel and as row deletion already did. A range becomes a single `#REF!`, since `A1:#REF!` does not parse.

- **A number wider than its column was cut off.** At width 8, 123456789 showed as `12345678`, a tenth of its value. An unformatted number now drops precision to fit (`1.23e+08`). A formatted number that does not fit shows `########`, as in Excel.

- **Control characters in text made an unreadable xlsx.** The save succeeded but Excel refuses the file. The save now fails and names the cell, name or sheet. Stripping the characters was the alternative; it would change data without asking.

- **Loading JSON with an integer over 4300 digits raised `ValueError`.** CPython's integer-string limit. `jsonload` now returns -1 and `inspect_file` returns `None`.

- **Floating-point comparisons disagreed with Excel.** `=0.1+0.2=0.3` gave FALSE. Comparisons, in formulas and in criteria such as `COUNTIF`, now round both sides to 15 significant digits, the precision Excel keeps. The rounding is relative, so `=1e-20=0` stays FALSE.

- **Overflow showed `inf`, and `0^0` gave 1.** Excel has no infinity: `=1e308*10` and a `SUM` that overflows now give `#NUM!`, as does `0^0`. Typing `1e400` into a cell now stores it as text, as Excel does, where it was the number infinity.

- **Date serials before 1900-03-01 were a day off.** `=DATE(1900,1,1)` gave 2 and `=DAY(0)` gave 30. Conversions now follow Excel's phantom 1900-02-29 (serial 60), so serial 1 is 1900-01-01, `=DAY(60)` is 29, and `WEEKDAY` counts from the serial as Excel does. A date format shows serials 0 and 60 as plain numbers.

- **`NOW()` and `TODAY()` were not volatile.** They kept their first value until their own cell was edited.

- **Search missed spilled values, error codes and text results.** Searching `42` did not find a spilled 42, and `DIV` did not find `#DIV/0!`.

- **Swapping rows or columns reversed a range.** `=SUM(A1:A2)` became `=SUM(A2:A1)`. A range keeps the orientation it was written in.

- **Circular-reference markers stayed on cells a row insert had moved.**

- **A number format past 30 decimals was accepted.** `:f .400f` printed 400 decimals. Such a spec is now not a number format, as Excel allows 30.

- **Criteria functions rejected a one-cell range.** `=COUNTIF(B2,5)` gave `#VALUE!`, as did `SUMIF`, `AVERAGEIF` and the `*IFS` functions: a one-cell range reaches a function as a single value, not a range. They now accept it. An error in that cell, or in the criterion, is now a value to test, as it already was inside a larger range: `=COUNTIF(B3,5)` over `#DIV/0!` is 0, and `=COUNTIF(A1:A9,NA())` counts the `#N/A` cells.

- **`limitations.md` said xlsx fonts and column widths were neither read nor written.** 0.7.0 made them round-trip. The page now lists what crosses and what does not.

## [0.7.0]

### Security

- **Opening a PYTHON-mode workbook asks first.** Its formulas are `eval()`ed, so a file with only formulas ran Python with no prompt. A missing or unknown `mode` loads as PYTHON, so this covered most v1 files. The AST check does not bound this: `"{0.__globals__[os].environ[HOME]}".format(SUM)` passes it and reads the environment, and `sum(1 for _ in range(10**100))` hangs the load. Such files now raise the trust prompt. Declining loads the formulas unevaluated, showing `#N/A`, until the file is reopened and approved. Headless runs need the new `--trust` flag to evaluate them.

- **`./gridcalc.toml` can no longer set `sandbox` or `editor`.** A config in the launch directory could disable the trust prompt, which ran a workbook's code block unasked, or name the command `:e` runs. Both keys are now ignored there with a warning. They still work in the user config.

- **The startup trust prompt shows control characters as escapes.** The code preview went to the terminal raw. `ESC [8m` in a comment concealed every later line, so the user approved code they could not see.

### Added

- **Saving over an xlsx asks first when the file has features gridcalc cannot write.** The save rewrites the file from the workbook, so merged cells, comments, charts, images, fills, borders, font sizes and colours, frozen panes, row heights, other alignments and number formats such as currency were lost without notice. `:w`, `:wq` and `:xlsx save` now list them and ask. Detection reads the file's markup, so a style defined but unused also counts. Files gridcalc wrote never trigger it.

- **`:help` and Tab completion on the `:` line.** `:help` lists every command; `:help f` shows one command's usage, and for `:f` the format specs such as `,.2f`. Tab completes command names, subcommands, sheet, model and range names, choices and file paths. Both read the shared registry and a new `VIEW_COMMANDS` table, which replaces the `if` chain in `cmdexec`, so a new command is dispatched, completed and listed from one entry.

- **`examples/example_excel.xlsx`**, `example_excel.json` saved as xlsx.

### Fixed

- **Formatting a spilled range did not last.** `:f` on the cells a dynamic-array formula spills into styled those cells, but spill cells are rebuilt on every recalc of their anchor and saved as `null`. The format vanished on the next edit that recalculated the anchor, and on save and reload. A spill cell's style is now its anchor's: formatting any cell of a spill formats the anchor, and rebuilt spill cells copy it. This differs from Excel, where each spilled cell keeps its own format, because gridcalc stores formatting only on cells with content. Ctrl-B and Ctrl-U now go through the same path.

- **The workbook default format (`:gf`) was not saved to JSON.** `jsonsave` wrote only the column width under `format`, so `:gf $` was lost on reload. It is now saved as `format.fmt`.

- **xlsx export dropped named ranges.** Formulas using a name reloaded as `#NAME?`. OpenXLSX has no API for defined names, so they are inserted into `xl/workbook.xml` after the write. A sheet-less name is written as a sheet-local name on every sheet, because it resolves on the formula's own sheet; a single global name would bind it to one sheet.

- **xlsx export dropped column widths.** The uniform width (`format.width`, in characters) is written as each sheet's `defaultColWidth`. The web view's per-column pixel widths are written as `<col>` widths, assuming a 7-pixel digit (Calibri 11 at 96 dpi), so they convert approximately. `:xlsx load` reads both back.

- **xlsx export and import dropped bold, italic and underline.** They are now written as xlsx fonts and read back. Each distinct combination of number format and font bits shares one cell format, so 17 bold labels add one font and one cell format rather than 17.

- **xlsx export and import dropped number formats and alignment.** Only date formats crossed. The rest now map both ways:

  | gridcalc | xlsx |
  |---|---|
  | `$`, `%`, `I` | `0.00`, `0.00%`, `0` |
  | `,.2f`, `.1%`, `.2e` (any `[,][.N][f\|e\|%]` spec) | `#,##0.00`, `0.0%`, `0.00E+00` |
  | `L`, `R` | left, right alignment |

  The workbook default format applies to cells without their own letter. Import turns each plain xlsx number format into a spec, so `$` comes back as `.2f`, which displays the same. `I` truncates and xlsx `0` rounds, so `2.7` shows `2` in gridcalc and `3` in Excel. `*` (bar chart) and number formats outside this grammar, such as currency symbols, do not cross.

- **`gridcalc-web` printed tracebacks at startup.** Without pywebview it now exits with `gridcalc-web needs pywebview: pip install 'gridcalc[web]'`. On Linux with Qt but no GTK bindings, pywebview logged its failed GTK import before falling back to Qt; gridcalc now requests Qt directly in that case. `PYWEBVIEW_GUI` still overrides.

- **`make build` uninstalled optional dependencies.** Its `uv sync` removed the `web` extra, the `docs` group and a hand-installed Qt backend, so `gridcalc-web` stopped working after a rebuild. `build`, `build-abi3` and `upgrade` now sync with `--inexact`. `make sync` stays exact, as the one target that resets the environment to the lockfile.

## [0.6.2]

### Changed

- **`:pd` reads and writes CSV, TSV and JSON only.** Excel and Parquet needed `openpyxl` and `pyarrow`, which `[extras]` does not install, so both failed. `:xlsx` covers Excel. Any other extension returns -1; before, `.foo` got CSV written into it.

### Fixed

- **`:pd load` dropped, shifted and rewrote data.**

  - pandas' NA markers dropped cells reading `NA`, `N/A`, `None` or `null`.

  - Its float parser rounded `0.30000000000000004` to `0.3`.

  - A row longer than the header became the index, so its first field vanished and the rest moved one column left.

  - Repeated or blank headers loaded as `a.1` and `Unnamed: 1`.

  - JSON strings such as `"007"` became numbers, and date-like strings in columns such as `date` or `modified` became timestamps.

  CSV and TSV now load exactly as `:csv load` does. JSON values keep their type: strings stay labels and booleans become `=TRUE`/`=FALSE`.

- **`:pd save` wrote label quotes and float artefacts.** A label entered as `"007` exported with its quote. Integers in a column with a blank exported as `120.0`. JSON floats were rounded to 10 digits. JSON is now written with the stdlib `json` module, because pandas' `to_json` caps precision at 15 digits.

- **`:pd load` without pandas emptied the active sheet.** pandas is an optional extra. `:pd load` cleared the sheet, then `pdload` raised `ImportError` before the rollback ran. `:pd save` raised too. `pdload` and `pdsave` now return -1 without pandas. `:pd` also checks for pandas before touching the sheet, so it can show the install hint. Relying on -1 alone would restore the sheet but report only "Failed to load".

- **Every save failed on Windows.** Atomic saves fsynced the temp file through a read-only handle, which Windows rejects with `EBADF`, so JSON, CSV, xlsx and `:pd` saves all returned -1.

- **Windows read and wrote workbooks in cp1252.** JSON, CSV and `:pd` JSON files, the trust-prompt inspection, and the `:e` temp file were opened without `encoding=`, so Windows used its locale encoding. A workbook saved there with an accented letter did not load elsewhere, text outside cp1252 could not be saved, and a non-UTF-8 CSV loaded as mojibake instead of failing. All now use UTF-8.

- **`:e` could not start an editor named by a Windows path.** The command was split with POSIX `shlex` rules, so `EDITOR=C:\tools\vim.exe` ran `C:toolsvim.exe`. Windows now receives the command line unsplit.

- **Wheel builds failed their test step.** On Windows, the integration `conftest.py` imported `fcntl` and `termios` before its `pty` skip, so collection failed and hid the Windows bugs above. On other platforms, the `pdsave` case in `test_save_atomic.py` ran without pandas, which the wheel test env does not install.

## [0.6.1]

### Changed

- **Deleting a referenced row or column gives `#REF!`.** A reference to a deleted line becomes `#REF!`, and a range whose edge was deleted shrinks, as in Excel. Before, the reference silently read the neighbouring cell.

- **xlsx import keeps each value's type.** Text such as `00123` or `=SUM(1,2)` stays a label, booleans import as `=TRUE`/`=FALSE`, and known error codes as `=#N/A`-style formulas. Values used to cross the extension as input text and were re-parsed. JSON cells gain an optional `"label": true` so such labels survive a save; older readers ignore it.

- **`:w` saves in the format its extension names.** It shares `loader.save_workbook` with `--convert` and the web view's save. It asks before a format that drops formulas, sheets, names, models or code, and before overwriting a different existing file.

- **Undo covers the whole workbook.** Sheet add, delete, rename and move, `:name`, `:unname` and `:mode` are undoable, and undoing a structural operation restores every sheet it rewrote. Entries hold the `Sheet` object rather than its name, so a rename no longer orphans them. A structural entry copies every sheet's cells, about 6.4 MB on a 3-sheet, 25k-cell workbook. JSON snapshots were smaller but drop solver-written values and re-run code, and recalc dominates restore time either way. `UndoManager.undo`/`redo` now return whether an entry was applied; `clear()` and `rollback()` are new.

- **Formula coercion follows Excel.**

  - Text comparison and `SWITCH` ignore case.

  - `=""+1`, `="nan"+1` and `="1_000"+1` give `#VALUE!`, and typed `1_000` is a label.

  - Number-to-text uses 15 significant digits.

  - Aggregates count a bool or numeric text typed as a direct argument (`=SUM("3",TRUE)` is 4). Values from cells are still skipped.

  - `IF`/`IFS` give `#VALUE!` for a text condition and pick element-wise over an array condition.

  - An error cell inside a range stays in its element, so `VLOOKUP`, `INDEX`, `FILTER` and `IFERROR` over the range work. `SUM` still returns the error, and the `SUMIF` family returns one only from a matching row.

- **The solver refuses models it used to solve wrongly.** Strict `<`/`>` tighten by one on integer rows and are refused elsewhere. Integer variables with a quadratic objective, text parameters, and non-finite bounds or goal targets raise an error naming the cell. A solve stops at 60 s with `TIMEOUT`.

### Fixed

- **Saves were not atomic.** A failed write left a truncated file, and xlsx export deleted the original before creating the new one. Every save now writes a temp file beside the target and renames it into place.

- **Numbers lost digits on load.** JSON load, `pdload` and xlsx import formatted non-integer doubles with `%g`, so 1234567.891 reopened as 1234570. `csvsave` wrote `%g` too.

- **`:w` after opening an `.xlsx` wrote JSON over it.**

- **Saving a workbook opened formulas-only deleted its code block.** The withheld code is now written back unexecuted.

- **The web bridge ran calls concurrently.** pywebview runs each JS call on its own thread, so a save could mark the workbook clean after an edit it had not written, which disarmed the close guard. Every `Api` method now holds one lock, and the client sends mutations in order. Solves hold the lock, so the grid does not redraw until a solve finishes.

- **Opening a file discarded unsaved work.** `:o`, `:xlsx load`, `:csv load`, `:pd load` and the web view's open now ask first. Opening clears undo history; before, `u` after `:o` applied the old file's history to the new one. `:csv load` of a missing file no longer empties the sheet.

- **The TUI session ended on resize, on `:e`, and on Ctrl-C.** Shrinking the terminal made the next draw write past its edge. `:e` with a multi-word or missing `$EDITOR` raised after `endwin()`. Ctrl-C quit without asking about unsaved changes.

- **Some edits did not mark the workbook modified**, so `:q` quit without asking: undo, redo, Backspace, Ctrl-B/Ctrl-U, `:width`, `:opt def` and `:opt undef`.

- **Undo history lost entries.** Visual-mode delete saved one entry per cell, so deleting more than 64 cells dropped the oldest. A failed `:goal`/`:opt`, a cancelled `:m` or a failed `:csv load` cleared the redo stack.

- **A malformed `fmt` in a JSON file made `jsonload` raise after wiping the workbook.** It now returns -1 with the workbook unchanged. A NUM of inf saved as `Infinity`, which is not valid JSON, and reloaded as a label.

- **xlsx import failed or dropped data on ordinary workbooks.** One shared or array formula failed the whole load and hid the reason. A chartsheet failed it too. Empty sheets were dropped, the 1904 date system was ignored, cells beyond 256x1024 vanished silently, and the previous workbook's code and models survived. Shared and array formulas now import their cached values, and both they and dropped cells are counted in a warning.

- **xlsx export wrote a cached 0 for text formula results and accepted sheet names Excel rejects.**

- **Solver-written cells had empty or stale source text.** Solve and `:opt sens into` wrote `text=""`, and goal seek left the old text, so copy, paste, fill and edit produced blanks or the old number.

- **Web edits landed in the wrong place.**

  - Incremental find moved focus to the grid, so the rest of the pattern was typed into a cell.

  - A late `cell_source` reply put the previous cell's text in the formula bar, and replaced a key typed right after Enter.

  - Fill-handle drag of a multi-row block copied only its first row.

  - Cut, then paste at the sheet edge, deleted the cells that did not fit.

  - Pasting empty clipboard text blanked the active cell.

- **Smaller web view fixes.** Ctrl+S/O/K/F work while editing a cell. Sheet delete asks first. Solver annotations clear on undo, redo, commands and formatting. Status-bar totals and find hits refresh after undo, redo and open. An overflowing selection sum no longer blanks the totals. Goal seek rejects `1,5` instead of reading 1. Solving a selection that replaces the `default` model marks the workbook modified.

- **Smaller TUI and CLI fixes.** The `:name` range prompt accepts `A1:B3`. The startup trust prompt classifies `numpy>=1` by module name, and loads formulas only when stdin is not a terminal. `:th` on the last row stays on the sheet. Invalid UTF-8, a non-integer `width` and an unknown `format` in `gridcalc.toml` warn instead of raising or being ignored. Terminals without colour or cursor control, such as vt100, start. `gridcalc new.json` for a missing file starts an empty workbook with that name.

- **Recalc stopped propagating.** Undo, `:clear`, `:sort`, `:name`, `:unname`, a `:mode` round trip and sheet rename left the dep graph stale. A mixed-case named range registered no dependencies, and consumers of `OFFSET` and `RAND` were never recomputed. A full recalc now always rebuilds the graph; invalidating at each write site was rejected because undo, sort and the CLI write cells directly. `tests/test_dep_graph.py` compares the graph with a fresh rebuild after every operation, its undo and its redo.

- **An unqualified range on two sheets returned one sheet's total on both.** The per-recalc range cache was keyed on the reference's sheet qualifier, which is None for a bare range.

- **`=A1` over an empty cell gave NaN, and a boolean formula result read back as text**, so `=IF(A1,...)` and `=A1+1` over it were wrong.

- **Names ending in digits were misread.** Reference rewriting had no identifier boundary, so inserting a column turned `LOG10` into `LOH10`. The lexer read `LOG10(`, `ATAN2(`, `DAYS360(`, `IMLOG10(`, `IMLOG2(` and `SUMXMY2(` as cell references, and `T.DIST.2T`/`T.INV.2T` failed to parse. `tests/test_builtins_smoke.py` now calls every registered function from a formula.

- **`rename_sheet` missed quoted references and sheet-bound names, and wrote names needing quotes unquoted**, which did not parse.

- **PYTHON mode marked dependency chains longer than 100 cells as `#CIRC!`**, and a cell name inside a string literal as a self-reference. CSV and pandas loads recalculated once per cell: 8000 cells took 8.2 s, now 12 ms.

- **Excel functions returned wrong values in EXCEL mode.** Their tests called the Python implementations directly or ran in PYTHON mode. `tests/test_excel_functions.py` now evaluates them through formulas.

  - `ROUND(x,n)` gave `#VALUE!` and rounded halves to even. `ROUNDDOWN`, `TRUNC`, `FLOOR`, `CEILING` and `MROUND` leaked float error (`ROUNDDOWN(4.35,2)` was 4.34) and broke Excel's sign rules.

  - `INT(-2.5)` was -2, `LOG(100)` was ln 100, `ATAN2` swapped its arguments, and `LN` and `PI()` did not resolve.

  - Text functions rendered numbers with `str(float)`, so `LEN(12345)` was 7.

  - `DATE` did not roll months and days over. `WEEKDAY`/`WEEKNUM` types 11-17, `DATEDIF` MD/YM/YD and holidays in `NETWORKDAYS`/`WORKDAY` were wrong or missing.

  - `MEDIAN`, `STDEV`, `VAR`, `MODE` and other statistics took one argument, and `SUMPRODUCT` exactly two.

  - `XLOOKUP` failed on a horizontal lookup, and its exact modes applied wildcards. Approximate `VLOOKUP`/`MATCH` compared text case-sensitively.

  - `TEXT`, `FIXED`, `DOLLAR`, `TRIM`, `SEARCH`, `VALUE`, `INDEX`, `LARGE`/`SMALL`, `AVERAGE` of no numbers, `PV`/`FV`/`PMT` with a fractional nper, and `NORM.S.DIST` tails had further Excel divergences.

- **The optimiser read a formula cell between the model and a decision variable as a constant.** With `B1 =2*A1` and `=B1<=10`, it returned `A1=100` as `OPTIMAL`. Helper formulas are now inlined through any chain, and one that cannot be expressed raises `NotLinear` naming it. Inlining was chosen over refusing because helper cells are the normal way to structure a model.

- **Goal seek crashed on an empty variable cell and used a fixed absolute tolerance**, so `=A1*1E-9` sought to 1.234567e-7 stopped at 124. It also ran a full recalc per step: 30 steps beside 5000 formulas took 2.4 s, now 2 ms.

- **The solver held the GIL with no time limit and ignored `Highs_run`'s status**, so a hard MIP froze the TUI and the web view and could not be interrupted.

## [0.6.0]

### Added

- **Headless mode: the solve/goal/sweep pipeline without a screen.** `gridcalc book.json` still opens the editor, but any operation flag turns the same command line into a batch run that never touches curses -- so the thing gridcalc is actually for, optimization with spreadsheet semantics, can be driven by cron, CI, a Makefile, or another program. Excel's Solver needs a human in a dialog and PuLP needs the model rewritten as code; this needs neither, because the model already lives in the sheet and the sheet is the input file.

  `--solve [MODEL|SPEC]` runs a saved model (`default` when bare) or an inline one, `--sens` and `--diagnose` add duals and failure explanations, `--sweep` re-solves across a right-hand-side range, `--goal` seeks, `--eval` evaluates a formula against the workbook, and `--convert` writes the workbook out in the format the extension names. The spec strings are the terminal's: `--solve 'max B4 vars A4:A5 st D4:D6'` is the argument of `:opt`, parsed by the same module, so a spec that works in one works in the other.

  Three decisions worth stating. **Nothing is written unless asked** -- solve and goal report and leave the file alone, `--apply` writes into the grid, and that only reaches disk with `--convert`; there is deliberately no in-place overwrite, because a batch tool that rewrites the workbook you questioned is one you cannot safely run twice. **JSON is the default output** and its schema is documented as a contract (`docs/reference/cli.md`), dumped with `allow_nan=False` so a non-finite number is a loud failure rather than `Infinity` tokens no conforming parser accepts; every numeric field goes through the same null-for-non-finite rule. **The exit code carries the answer**: 0 succeeded, 2 ran and came back negative (infeasible, unbounded, did not converge), 1 never ran. In CI that is the difference between "the plan is infeasible, alert someone" and "the job is broken".

  Three new core modules, all of which the architecture guard now proves import without pulling in curses -- if they did, `--solve` would need a terminal. `gridcalc.optspec` holds the `:opt`/`:goal` grammar, moved out of `tui/solve.py` (which imports curses) so both frontends parse one implementation rather than two that start identical. `gridcalc.report` holds the JSON shapes, which `web.Api` now calls instead of building its own by hand. `gridcalc.cli` is the mode itself. 37 new tests.

- **xlsx dates are read, rendered, written back, and understood by criteria.** A date in a spreadsheet is a number wearing a number format -- `2024-01-01` is `45292`, and only the format says it is a date at all -- so a reader that drops the format turns a date column into five-digit floats, which is what the limitations page used to promise. `_core.xlsx_read` now reports each cell's number-format code and numFmtId alongside its text; `gridcalc.dates` decides which codes mean "date" and renders serials through them; `Cell.fmtstr`, which already carried a Python numeric spec, carries the format code too, and the display layer picks the language at render time. Both frontends got it at once, because both format through `display.cell_text`.

  `:f yyyy-mm-dd` needed no new code path -- `apply_format` already routed an unrecognised spec to `fmtstr` -- so the same command sets a date format in the terminal and the desktop app. `xlsxsave` writes the format back, and `COUNTIF`/`SUMIF` convert a date operand (`">1/1/2020"`) to a serial before comparing, which is the difference between a right answer and a string comparison where `"9/1/2020"` sorts after `"10/1/2020"` and the count is quietly wrong.

  Classification is deliberately conservative: a format must contain a real date token, evaluated after quoted literals and colour sections are stripped, so `0" days"` stays a number. A misread in that direction turns a price into a year. The epoch is 1899-12-30, which matches Excel for every serial above 60 -- the range every real workbook lives in -- rather than reproducing its phantom 1900-02-29. The conversions moved out of `libs/xlsx.py` into `gridcalc.dates` so the function library, the display layer and the criteria parser share one copy of that offset. 71 new tests.

- **The docs cannot go on denying a feature that shipped.** `docs/reference/limitations.md` listed `LAMBDA`, its higher-order helpers and `OFFSET` as unsupported and said dynamic-array results pack into their origin cell; `docs/topological.md` opened with "proposal, not implemented". All of them had shipped, two releases earlier in some cases, and a reader who trusted either page concluded the feature was missing. `tests/test_docs_conformance.py` now asks the engine rather than the page: every function the limitations page names in a bullet is called with no arguments, and an unknown name answers `#NAME?` where a known one gets as far as its arguments and answers `#VALUE!`, which separates the two without a registry to consult -- there is no single registry, since `LET` and `LAMBDA` are special forms in `_eval_call` and only the library functions are in `BUILTINS`. One of the four guards the probe itself, so a probe that answered "absent" for everything cannot quietly make the others vacuous. Design notes are in scope here where the command tests exclude them: a status line is a claim about the code, not a proposal. 4 new tests.

- **The web bridge's file API rests on two properties, and they were prose.** `Api.save` and `open_file` deliberately take any path the caller passes -- see the "Trust model" section of `gridcalc/web`'s module docstring -- and the argument that this is a feature rather than a hole depends on the window being built from inlined HTML rather than a URL, and on cell content rendering as escaped React text nodes. Either one quietly changing would turn the bridge into an arbitrary local file read/write primitive for whatever the view then loaded, with nothing failing. Both are now tests. 2 new tests.

### Changed

- **uv builds against a managed interpreter, not whichever one is already installed.** `make build` on a fresh clone failed in CMake with `Could NOT find Python (missing: Interpreter Development.Module)`. The cause is not the version: uv only *downloads* an interpreter when nothing compatible is present, so a system `/usr/bin/python3.14` satisfied the request and was used, and a distro python splits its development headers into a separate package the extensions cannot build without. `pyproject.toml` now sets `python-preference = "only-managed"`, so uv fetches its own interpreter -- which always carries the headers -- and a clone builds with no prerequisite beyond uv itself. Verified from scratch with no managed 3.14 present: uv downloads 3.14.7 and `make build`, `test`, `typecheck` and `docs` all run with no argument. CI already did the equivalent by calling `uv python install` explicitly, which is why it never saw this. `.python-version` stays at 3.14 and `requires-python` still spans 3.10-3.14; a contributor who wants their own interpreter can pass `--python-preference system` once its `-dev` package is installed.

- **Documentation reconciled against the code.** Beyond the two pages above: `TODO.md` listed `OFFSET` and `LAMBDA`/spill as open work; said the web frontend had no code-block trust flow and that `loader.load_workbook` was hardcoded to `LoadPolicy.formulas_only()`, both fixed in 0.5.1; described the `_core.xlsx_write` path as writing evaluated values only, when EXCEL mode has round-tripped formulas for some time; and carried the docs site as an open task with the site built and three `make` targets driving it. `docs/web.md` still described the client as an inline `_HTML` string in its body text, and listed constraining `save` paths as open after the opposite was decided in 0.4.0. Each is now struck with what actually happened, in the pattern that file already used, rather than deleted -- the reasoning is why the seams are where they are.

### Fixed

- **The aggregates took exactly one argument.** `SUM`, `AVG`, `MIN`, `MAX`, `COUNT` (`engine.py`) and `AVERAGE` (`libs/xlsx.py`) were each `def f(x)`, so `=SUM(A1:A3, B1:B3)` and `=SUM(A1, 5)` -- among the most common things anyone writes in a spreadsheet -- answered `#VALUE!` where Excel sums them. They now take up to any number of arguments and flatten ranges, arrays and scalars into one numeric list, skipping text and bools exactly as the single-argument path already did, so `=SUM(A1:A3, C1)` and `=SUM(A1:C3)` agree.

  Each keeps `def f(x, *rest)` rather than `def f(*args)`: `=SUM()` is a syntax error in Excel and stays a `#VALUE!` here, which a bare `*args` would have silently turned into 0. One argument still takes the original path, so an ndarray operand is read whole (`x.sum()`, `x.size`) rather than element by element.

  Nothing in the suite called an aggregate with two arguments, which is why it survived this long; 13 tests now do.

- **`make release` could tag a version it had not applied.** The recipe bumped `pyproject.toml` with `sed -i ''`, the BSD spelling, which is a syntax error on GNU sed -- so on Linux the bump silently did nothing. Because the steps were joined with `;` rather than `&&`, the failure did not stop anything: `git tag -a v0.6.0` still ran, against a tree that still said `0.5.1`, and `build-publish.yml` fires on `v*` tags, so that mislabelled tag is what would have been published. The edit now goes through `scripts/bump_version.py`, which validates the version string, refuses if the `version =` line is missing or already at the target, and exits non-zero either way; the steps are chained with `&&` so nothing reaches `git tag` unless everything before it succeeded.

- **The PTY integration suite raced its own screen and flaked, on a different test each run.** `wait_for` returned the buffer at the instant its needle appeared, and curses paints a screen in pieces -- the status line carrying the active cell's contents goes out before the grid body. So a test that waited for a string in the status line and then asserted on something in the grid was reading a half-drawn screen: it passed on a machine that filled the pty in one read and failed on one that did not. `wait_for` now keeps reading until the child has been quiet for a moment, which is the observable end of a redraw, and `make test-tty` passes repeatedly instead of failing one arbitrary test per run.

  This also exposed a test that was only ever passing on stale output: `test_opt_sens_into_cells_writes_the_block` cleared the Python-side buffer and nudged the cursor to force a "second" render, but the clear did not empty the *pty's* buffer, so what it read was the first render arriving late. With the buffer genuinely empty there was nothing to find -- a cursor move emits a small diff, not a repaint. The settled render already contains the block, so the dance is gone.

- **The xlsx writer gave a cell another cell's number format.** `auto styles = doc.styles()` copies the `XLStyles` object, so `create()` returned an index into the copy's own vector while the saved file's style table had grown differently: the second distinct format was written at an index that, in the file, still held the first. A sheet with a date column and a timestamp column came back with two date columns. Found by round-tripping the dates fixture, which is why the test asserts distinct formats stay distinct rather than merely that dates survive.

- **Copying a cell containing a tab or a newline to the OS clipboard rewrote it.** `rows_to_tsv` replaced both with spaces, on the reasoning that TSV has no quoting -- so a label holding either came back changed, silently, and only for the user who happened to have one. A copy-paste that corrupts a cell is worse than one that fails. Cells needing it are now wrapped in double quotes with their own quotes doubled (RFC 4180, which is also what Excel, Numbers and Sheets put on the clipboard for such a cell, so this is not a gridcalc dialect), and `tsv_to_rows` understands the quoting on the way back, including a field that spans newlines. A cell containing a bare `"` has to be quoted too: `"x"` written verbatim would come back as `x`, because nothing distinguishes an unquoted quote from a field the writer quoted. Cells needing none of it still cross verbatim, and the parser is pinned byte-for-byte against the old split-on-delimiters one for every input with no quote in it -- trailing empty rows and cells included -- so anything already sitting in a clipboard keeps meaning what it meant. Junk after a closing quote and an unterminated quoted field both keep the user's bytes rather than dropping them. 28 new tests.

## [0.5.1]

### Added

- **The desktop app asks before running a workbook's code.** A JSON workbook can carry a Python code block, and the web frontend loaded every one of them formulas-only with no way to say otherwise -- so `example_hybrid.json` opened as a grid of `#NAME?` and stayed that way. It now opens the same dialog decision the curses frontend prompts for: cell and formula counts, the modules named split into classified / I-O / unclassified / blocked, and the code itself, gathered by parsing the file rather than running it. `Run code`, `Formulas only`, `Cancel`, with unclassified modules needing their own answer (the prompt's `[u]`, for the same reason: approving a file vouches for what the lists know about, and "not blocked" was never the same claim as "safe").

  The bridge grew `inspect(path)` and `pending_trust()`, and `open_file(path, policy)` a second argument. Anything but an explicit `load_code` loads formulas only, so a client bug cannot run a workbook by accident, and a file needing a decision that has not been made comes back `needs_trust` with nothing loaded. A workbook named on the command line is already open, formulas-only, by the time a window exists to ask in -- so the dialog comes up over the sheet the user can already see, rather than in front of nothing.

- **`load_workbook` takes a `LoadPolicy`**, and `loader.needs_trust` decides when a frontend has to ask. With the sandbox off it answers "never": no prompt would be shown, and withholding the code would leave the workbook broken for the one user who has said they want it run. That was already the curses rule at startup; it is now in the loader, where both frontends get it.

### Fixed

- **An error stopped being an error when read through a reference.** `Grid._cell_lookup_value` returned `cl.val` -- the NaN standing in for the value an errored cell does not have -- and never looked at `cl.err`, so the code was dropped at the reference boundary. `=1-A1` over a `#NAME?` produced an untyped NaN that rendered as the bare string `ERROR`, `=SUM(A1:A3)` the same, and every function that reports on an error could only see a number: `ERROR.TYPE` answered `#N/A` whatever it was given, `ISNA` answered FALSE over an `#N/A`, `IFNA` did not fire. The evaluator was already written for this -- `_eval_range` returns an error the moment a cell read yields one -- so the fix is the reader honouring `err`, plus three consequences of errors now actually arriving: `ERROR.TYPE`/`TYPE` and the `ISBLANK`/`ISNUMBER`/`ISTEXT`/`ISLOGICAL` predicates see the error instead of being short-circuited by it (Excel answers FALSE, not the error), and the COUNT family reads its ranges error-tolerantly, since Excel's `COUNT` ignores error values in a reference where `SUM` propagates them. `ISERROR`'s NaN arm stays: it is not covering for a lost code but for the values Excel has no name for, such as a HYBRID `py.*` function returning `float("nan")`. 36 new tests.

- **A literal overwriting an errored formula inherited its error.** `_setcell_no_recalc` reset every other result field and left `err` behind, which was invisible while nothing read it. Breaking a reference cycle by typing a number into one of its cells left `#CIRC!` on that cell, and once references started reporting errors it would have poisoned everything downstream.

- **`sandbox = false` in `gridcalc.toml` did not reach the trust prompt or the SANDBOX OFF banner.** Both read a `SANDBOX_ENABLED` imported by name at module load, and `configure_sandbox` rebinds it in `sandbox` -- so config could never change it and only the environment variable worked, because that one is read before either module imports. Both now read it through the module.

### Changed

- **Both console scripts parse their arguments with argparse.** The hand-rolled `sys.argv` checks got every convention wrong: `gridcalc --help` exited 1 and printed to stderr (so `gridcalc --help | less` showed nothing) while `gridcalc-web --help` exited 0, `-h` was recognised only as the *sole* argument -- `gridcalc -h book.json` tried to open a workbook called `-h` -- `--version` did not exist and was read as a filename, and the usage line interpolated `sys.argv[0]`, printing the absolute path of the venv shim. Both now take one optional positional, `-h/--help`, and `-V/--version`; an unknown flag is an error rather than a filename. `scripts/drive_web.py` follows, with `--window`/`--screen` as a mutually exclusive pair and the check name constrained to what exists.

- **The version is declared once, in `pyproject.toml`.** `gridcalc.__version__` was a second copy, and `make release` bumps only pyproject -- so the new `--version` flag would have reported the release before the last one from the first bump onward. `__version__` now reads the installed distribution's metadata, which is what the build wrote from pyproject; an uninstalled source tree reports `0+unknown (not installed)` rather than guessing. The read costs ~5ms on a 36ms import, `importlib.metadata` being already loaded by the time it runs.

- **The range-arithmetic block in `example_excel.json` no longer renders as `#SPILL!`.** `=sales - targets` and `=sales * 0.95` each return four values and sat in adjacent rows of column B, so the first one's spill range ran into the second one's anchor and both refused. They are now side by side in B18 and D18 under their own headers, with four clear rows beneath each. The file is one of the six a new user is told to open, and two error tokens in it read as a broken engine.

- **`make web-drive` crops its screenshots to the app window.** `screencapture` grabbed the whole display, so every shot carried the dock, the menu bar and whatever sat behind the window. The driver now finds its own window in the Quartz on-screen list by pid and passes that id to `screencapture -l`. `SHOT=--screen` (`--screen` to the script) restores the full-display grab, which is the one to use when the question is where the window itself sits; a missing window id falls back to it on its own. Both modes still need Screen Recording permission for the terminal.

## [0.5.0]

### Added

- **Quoted sheet names work in formulas: `='My Sheet'!A1`.** A name containing a space or punctuation could be created, and arrived through xlsx import, but no formula could name it -- the sheet was reachable in the tab strip and nowhere else. A doubled apostrophe is a literal one (`='It''s'!A1`). A single quote had no other meaning in this grammar, so nothing had to be disambiguated to make room for it.

- **`TRUE()` and `FALSE()` are accepted alongside `TRUE` and `FALSE`.** The lexer resolves the bare words to boolean literals before a function name is considered, so the call spelling parsed as a literal followed by stray parentheses and evaluated to `#VALUE!`. Only the empty call form is the literal; `TRUE(1)` still refuses.

### Changed

- **A workbook can no longer pull in any installed module by naming it.** `load_modules` imported everything the blocklist did not name and the trust prompt approved everything not blocked, so `runpy`, which runs a Python file, and `sqlite3`, which writes one, were loaded on a workbook's say-so -- and neither appeared in the prompt as a risk, because the prompt only had labels for "blocked" and "I/O". Modules that no list classifies are now refused, and refused *before* the import, so one with an import-time side effect does not get to run either. The prompt lists them on their own line and `[u]` approves them as a separate answer to `[a]`, rather than making "not blocked" mean "safe" -- the blocklist names the dangers known when it was written, which is the argument against using it as the gate. A version-pinned spec (`numpy>=1.24`) was classified from the raw string and so counted as unknown; it is parsed first now. 4 new tests.

- **`docs/security-plan.md` records that there is no resource boundary.** Workbook code runs in the application's own process, and AST validation permits loops and large allocations because neither is distinguishable from legitimate computation by inspecting a syntax tree: `while True: pass` hangs the application. Containing it needs a worker process with wall-clock and memory limits, not a stricter validator, so this is documented rather than fixed. The same pass corrected the module categories and a stale file path. `docs/dev/sandbox-isolation.md` is a new design note recording what a process boundary would take, what it would and would not buy on each platform, and why a curated module facade is the cheaper first move.

### Verified (no fix needed)

- **The HiGHS constraint matrix is not missing a terminal offset.** A review reported that `_opt.cpp` builds `a_start` with `m` entries where row-wise CSR needs `m + 1`, and called the result undefined behaviour. The C API takes exactly `num_row` offsets and appends the nonzero count itself (`Highs.cpp:582-596`, and `:633-635` for the Hessian); its own documentation says the array is of length `[num_row]`. Appending the offset would be inert rather than harmful, but it is not a fix. Nothing had exercised the extension boundary directly, so the claim could only be settled by reading vendored source; 3 tests now pin it by observation -- a model whose *final* row binds, a Hessian whose second column carries the only term keeping a variable off its bound, and a cross term in the lower triangle. Each was checked against a deliberately truncated `Highs_passLp`/`Highs_passHessian` call and fails there.

- **Renaming a sheet does not lose the web grid's cursor.** The per-sheet view entry is keyed by sheet name, which a rename changes, so the entry looked stranded. It is not: the entry is written on unmount from the closure of the last render, so it lands under the new name. Pinned by a test, which passes against the code as it stood.

### Fixed

- **Inserting or deleting a row rewrote references to *other* sheets.** Both text scanners rewrote every reference in the active sheet's formulas whether or not it carried a sheet qualifier, and never looked at the other sheets at all. Inserting a row on Sheet1 turned `=Data!A2` into `=Data!A3`, silently repointing it at a cell Data never moved, while a formula on Data reading `=Sheet1!A2` was left behind pointing at the wrong row. Both scanners now move exactly the references that resolve against the edited sheet, across every sheet in the workbook -- the rule `_shift_names` already applied to named ranges, and the two scanners are now one function rather than two copies that could drift. Found while testing quoted sheet names, not in the review that prompted this batch. 7 new tests.

- **Structural edits rewrote the text inside string literals.** 0.4.0 taught `adjust_refs` and `_expand_ranges` to skip quoted regions but missed the two scanners behind insert, delete and swap, so swapping two rows turned `="A1"` into `="A2"` and `="hello A2 world"` into `="hello A1 world"`. Excel's doubled-quote escape is handled, as it already was on the copy path. 6 new tests.

- **Comparing an empty cell answered wrongly, or not at all.** An empty cell reaches the evaluator as `None`, which orders against nothing: `=A1<A2` on two empty cells raised a TypeError that surfaced as a bare NaN with no error set -- a value that reads as a number. `=A1=0` answered FALSE where Excel answers TRUE. An empty cell now takes the type of whatever it is compared against and that type's zero, which is what arithmetic on it already did. An ordering that is genuinely undefined reports `#VALUE!` rather than a valueless NaN. 17 new tests.

- **`ISFORMULA` kept its old answer after the cell it names changed.** It was classed address-only alongside `ROW`, whose answer cannot change when the referenced cell is edited -- but `ISFORMULA` reports the cell's *kind*, so turning `A1` from a literal into a formula left `=ISFORMULA(A1)` reading 0 until something forced a full recalc. Its argument now enters the dependency graph. `ROW`, `COLUMN`, `ROWS`, `COLUMNS`, `ISREF` and `AREAS` stay address-only, being purely positional. 5 new tests.

- **A cut marked the web workbook dirty before anything changed.** Cut and copy both only fill the engine's clipboard buffer; the source cells are cleared later, by the paste that consumes them. Routing cut through the mutation path meant cutting and then cancelling reported unsaved changes over an untouched workbook. Paste already reports its own mutation. 2 new tests.

- **Reopening a workbook at the same path kept the previous one's cursor.** The web grid was keyed on filename and sheet index, so a second open of the same path changed neither and the grid never remounted: it kept a cursor and scroll position describing a workbook that had been replaced. A load counter now participates in the key and clears the remembered per-sheet positions, which is what keying on the filename was meant to achieve. 1 new test.

- **`make qa` failed on a clean checkout.** mypy checks against `python_version` 3.10, where typeshed carries no stdlib `tomllib`, so it resolved the running interpreter's copy instead and reported it as an unstubbed package; the `# type: ignore[import-not-found]` guarding the import named the wrong code and was itself flagged unused. `tomli` is now an unconditional *dev* dependency -- as a runtime dependency its `python_version < '3.11'` marker correctly excludes it from the 3.11+ venv that mypy runs in, leaving the branch it type-checks with no module to resolve -- and the import is a `sys.version_info` test rather than try/except, which mypy evaluates statically to pick that branch. Python 3.10 support is unchanged, and `tomllib.load` keeps its real signature instead of degrading to `Any`.

- **Exporting a workbook whose first sheet is still named `Sheet1` merged it into the next sheet.** OpenXLSX also calls its auto-created sheet `Sheet1`, so the writer treated the first payload sheet as already present, left the default unclaimed, and then renamed it to the *second* sheet: both sheets' cells landed in one worksheet, the first sheet's values were overwritten, and nothing reported an error. Since `Sheet1` is the name nobody renames, the default configuration was the broken one. The default sheet is now tracked as consumed independently of what it is called. Empty sheets were dropped by the same function for a different reason -- they contribute nothing to a cell payload, so the writer never learned they existed -- so `xlsxsave` now passes the workbook's full sheet list, which also settles export order rather than letting it fall out of whichever sheet held the first non-empty cell. The existing multi-sheet test renamed `Sheet1` before exporting and so met neither bug. 3 new tests.

- **A malformed field in a workbook file crashed the loader after it had already cleared the workbook.** 0.4.0 type-checked every *structure* `jsonload` reaches into, but not the scalar fields: a JSON number in `code` reached `ast.parse` and a number inside `requires` reached the requirement regex, raising from below the reset -- so the file was refused and the open workbook was gone, out of a function documented to report failure by returning -1. Both are now checked above the reset. `inspect_file` had the same gap and mattered more because `:open` calls it first, before the load. Separately, `:open` cleared cells, names and code itself before calling `jsonload`, so any unreadable file emptied the workbook, including the files the loader was already careful to reject without mutating; that pre-clear is gone, `jsonload`'s own reset being a superset of it. 10 new tests.

- **An error value in a constraint cell tore down the TUI.** `_opt` reports a failed HiGHS call with `std::runtime_error`, which nanobind exposes as `RuntimeError` -- a type neither `opt.solve` nor the `:opt` handler catches, so it escaped the command loop and took curses and the unsaved sheet with it. Reaching it needs nothing exotic: a constraint whose right-hand side reads an error cell arrives as NaN and HiGHS rejects the whole model. Bounds were already checked for NaN; the objective and constraint rows now are too, and they name the offending cell instead of reporting `Highs_passLp failed`. Native failures are normalised to `OptError` at the single boundary that calls the extension, so the three call sites cannot diverge. 4 new tests.

- **`IF` evaluated both of its branches.** `=IF(A1=0, "n/a", B1/A1)` -- the standard guard against dividing by zero -- answered `#DIV/0!`, because the evaluator materialised every argument and then propagated the first error among them. `IF`, `IFS`, `SWITCH`, `IFERROR`, `IFNA` and `CHOOSE` now evaluate only the arguments their result depends on; an error in the *condition* still propagates. Dependency extraction is deliberately unchanged and still walks every branch, so a cell read only by the branch not taken remains a dependency, and a self-reference in an untaken branch is still circular: a graph whose shape depended on the current values could not be topologically ordered before evaluating it (`docs/topological.md`). 14 new tests.

## [0.4.0]

### Changed

- **The client toolchain runs on Bun; Node and npm are gone.** `make web-build` failed outright on a machine with `nodejs` installed but not `npm` -- the two are separate packages on Debian/Ubuntu -- and the fix was to stop needing either. Bun is both the package manager and the JavaScript runtime, so `bun install` replaces `npm ci` and `bun --bun run` replaces `npm run` in the Makefile and in `.github/actions/build-web-ui`, which now sets up Bun instead of Node. `bun.lock` replaces `package-lock.json` (67 kB against 136 kB, 205 packages either way). Installs drop from 3.0s to 1.7s and the produced `static/index.html` is byte-identical to the one npm built, verified by hash.

  `--bun` is structural rather than decorative: without it `bun run` honours the `#!/usr/bin/env node` shebang in `node_modules/.bin` and silently shells out to Node, which passes on a developer machine and fails in CI, where no Node is installed. Every step was verified with a fake `node`/`npm` on `PATH` that exits 127, so any hidden fallback fails loudly instead of quietly working.

- **The vitest suite runs in happy-dom instead of jsdom.** 99 tests in 1.71s against 2.70s, a 1.6x cut, and one fewer dependency tree (205 packages to 176). happy-dom implements the pointer-capture, `scrollIntoView` and `ResizeObserver` APIs that the Radix primitives reach for, so the twenty lines of stubs `test/setup.ts` carried for jsdom are gone -- verified inert before removal, since every one sat behind an `if (!...)` guard that could no longer fire.

  It changes what the component tests assert against, so the comments justifying the Playwright layer were rewritten rather than renamed: happy-dom does no layout either, every box measuring zero, but unlike jsdom it *stores* `scrollTop`, so the old claim that it "reports `scrollTop` as a permanent zero" had quietly become false in four places including a Playwright docstring that exists because of it.

  `bun test`, Bun's own runner, was measured as the alternative and rejected. It needs a shim layer -- a DOM registrator, a hand-rolled `vi` global for 59 `vi.fn` sites, `expect.extend` for jest-dom, and `DEV=true` because `src/bridge/mock.ts` guards on Vite's `import.meta.env.DEV` -- and returns 2.63s, slower than vitest on happy-dom. It also runs every file in one process with no isolation: before an explicit `afterEach(cleanup)` was added, the full suite grew to 4.35 GB and crashed Bun itself. The speed was never the runner; it was the DOM.

- **The development environment is pinned to Python 3.14.** A new `.python-version` (there was none, so uv picked 3.13 by default). This is what lets a virtualenv reach the system GTK bindings, which are compiled per interpreter version -- see the `make web-run` fix below. uv's managed builds ship the development headers the C++ extensions need; a distro interpreter usually splits them into a separate package, and building against one without it fails in CMake with `Could NOT find Python (missing: Interpreter Development.Module)`. CI still tests 3.10 and 3.12.

- **`Grid.insertrow` / `insertcol` return `bool`.** They refuse an insert that would push a populated line off the fixed sheet rather than performing it -- see below. Callers that ignore the result are unaffected.

### Fixed

- **A selection solve ignored the "write the solution to the sheet" checkbox and overwrote the decision cells anyway.** The checkbox sits in the same row as the button it did not govern: `solveModel` sent `apply: applyToSheet`, `solveSelection` sent only coordinates and a sense, and `_run_solve` defaults `apply` to true. Unchecking the box and clicking the adjacent "Solve selection" destroyed exactly the cells the user had just protected. `apply` is now threaded through `solve_selection`, the TypeScript bridge type, the call site, and both mocks, so the dev server and the Chromium suite reflect the real behaviour. 6 new tests across Python and TypeScript; the omission existed at both ends, so each half was checked against the unfixed code separately.

- **Clearing or replacing a PYTHON-mode code block did not revoke what it had defined.** `_recalc_python` executed user code straight into the persistent evaluation namespace, so definitions outlived the block that made them: define `f`, use `=f()`, delete the code, and the formula kept answering 42. A replacement block inherited whatever the previous one had defined but it did not, and a block rejected by validation left the earlier definitions live. The namespace is now derived fresh from a clean base on every pass -- the discipline `_build_py_registry` already used for HYBRID, which is why HYBRID never had this bug. A third symptom the review that found this did not mention: the polluted namespace is handed to EXCEL/HYBRID evaluation as `builtins`, so a mode switch carried the leaked names along. The `_injected_names` unbind pass added in 0.3.1 is deleted, since a fresh namespace makes stale bindings structurally impossible. 5 new tests, all checked against the unfixed code.

- **Valid JSON that is not a workbook crashed the loader instead of being rejected.** `jsonload` reports failure by returning -1, but `[]`, `null`, a bare number or a string all decode cleanly and then raised `AttributeError` off the first `.get()`. `names` as a list did the same on `.items()`, and `format` as a list on `.get()`. Two more the review did not list: a name whose range is a number raised from `"!" in rng`, and a non-numeric `width` from the `4 <= w <= 40` comparison. Every structure the loader reaches into is type-checked; a malformed *optional field* is skipped and the rest of the workbook still loads, matching how `libs`, `requires` and `models` already behaved. 11 new tests.

- **Undoing a structural edit put the cells back but left the named ranges and column widths shifted.** `save_grid` snapshotted cells, cursor, format and sheet name and nothing else, so inserting a row and undoing it returned the data to rows 0-4 while `block` stayed at rows 3-5 -- `=SUM(block)` then silently computed over the wrong region, the failure mode `docs` has called the worst available since 0.3.1. Snapshots now carry named ranges and column widths. Three details are structural: the copy is deep, because a structural edit rewrites `NamedRange` objects in place and would otherwise mutate the snapshot recording it; membership is restored as well as coordinates, because a range that loses every line it covered is dropped from the list entirely; and the rollback entry carries the metadata too, or undo would work and redo would silently diverge. Metadata rides only on grid-level snapshots, so undoing a one-cell edit does not revert an unrelated `:name`. 7 new tests in a new `tests/test_undo.py`.

- **Copying a formula rewrote the text inside its string literals.** `adjust_refs` and `_expand_ranges` scanned raw formula text for anything shaped like a cell reference, and prose is shaped identically: pasting `="A1"` one column right produced `="B1"`, `="col A1 total"` became `="col B1 total"`, and `"A1:B2"` in a legacy string was expanded into a `Vec(...)` call. Both transformers now skip quoted regions, handling Python backslash escapes, Excel doubled-quote escapes, and single quotes -- which delimit strings in PYTHON mode and sheet names in Excel, and should be rewritten in neither. An unterminated literal swallows the rest of the text, on the principle that adjusting nothing beats corrupting something. Real references outside literals still shift. 12 new tests.

- **Inserting near the end of the sheet silently destroyed the last row or column.** The sheet is a fixed 1024x256 grid, so an insert at the boundary had nowhere to put the final line and simply dropped it, while the command reported success. `insertrow`/`insertcol` now refuse without mutating, and `_insert_lines` checks the whole count up front via a new `Grid.can_insert`, so a three-row insert with room for two is refused entirely rather than half-applied, and no undo entry is recorded for an edit that never happened. Two existing tests asserted the old behaviour -- that the boundary cell was `EMPTY` afterwards, which is to say that the user's data had been destroyed -- and were rewritten. 5 new tests.

- **Loading a workbook merged into the open one instead of replacing it.** The v1 path wrote its cells into whichever sheet was already open, so anything outside the incoming payload survived: open a two-cell workbook over a populated one and the old data was still there. The code path was worse and is a trust-boundary failure -- `LoadPolicy.formulas_only()` exists to say "do not run this file's code", but because `jsonload` only assigned `code` when permitted, refusing left the *previous* workbook's code in place and still callable. A load now resets sheets, cells, the dep graph, names, models, libs, requires, code and the evaluation namespace before populating. The reset sits after every failure return, so a rejected file cannot leave a half-cleared workbook behind -- pinned by its own test. 6 new tests.

- **`Api.viewport` returned negative sizes for an out-of-range origin.** The origin was clamped at zero but the ends derived from the unclamped value, so `viewport(999999, 0, 10, 10)` answered `rows: -998975`. A virtualising client sizes its spacers from those numbers, and a bridge boundary should not hand back arithmetic that cannot describe a rectangle. 7 parametrized cases.

- **A refused bridge call was reported to the user as a successful edit.** The guards in `Grid` and `useWorkbook` catch a *rejected* call -- the marshalled Python call threw -- but a call can resolve normally and still report that it did nothing: `Api.paste` answers `{ok: false}` when there is no clipboard. Treating every non-null result as success marked the workbook dirty, bumped the revision and refetched the viewport for a mutation that never happened. A shared `failureOf` helper now distinguishes the two, and a refusal is reported like a rejection. 7 new tests.

- **Saving or deleting an optimization model left the status bar claiming a clean workbook.** Models are workbook state -- `jsonsave` serializes them -- and the bridge marks the workbook dirty on both, arming the *native* close guard. The dialog refreshed only the model list, so the status bar showed no unsaved-changes marker while closing the window then asked about unsaved work; a user trusting the status bar could discard a model they had just defined. 3 new tests, one of them asserting a *rejected* save still reports no change.

- **`make web-run` could not start the app.** It never passed `--extra web`, so `uv run` resolved an environment without pywebview and the entry point died on `import webview` -- while `web-drive`, two targets below, had always passed it and the target's own comment said it was needed. Fixing that exposed the real blocker: pywebview draws in the platform's native webview and needs a GTK or Qt backend, which is not a Python package uv can resolve. `web-run` and `web-drive` now probe for the system GTK bindings and add them to `PYTHONPATH` only when they genuinely import, so a mismatched virtualenv falls through to pywebview's own "install a backend" message rather than an `ImportError` traceback. The probe is lazily expanded, so it never runs for `make test`. `docs/install.md` documents the backend requirement, which `pip install 'gridcalc[web]'` alone does not satisfy on Linux.

- **A fresh checkout could not follow its own build instructions.** `docs/install.md` says to run `make build` then `make web-build`, but the packaging config force-includes the web bundle that `make web-build` produces, so `make build` failed on a clean clone with `FileNotFoundError: Force-include source 'src/gridcalc/web/static/index.html' not found`. `make build` now generates an inert placeholder when the bundle is absent, which keeps the terminal-only path buildable with no Bun installed. It cannot masquerade as a real build: `_load_html` refuses to open a window on its marker, it omits the `id="root"` mount point the CI action greps for, and the release workflow's distribution check now rejects it explicitly -- that check previously verified only that the bundle was *present*, so a placeholder would have shipped a wheel with a dead UI. 3 new tests, and the existing one rewritten -- it branched on whether the developer happened to have built the frontend, so it could not cover the new states.

- **`make test-stdlib` could pass against code that was no longer in the tree.** uv keys its built-wheel cache for a local path on the project metadata rather than the source files, so editing `src/gridcalc/*.py` did not invalidate it and the target happily reinstalled a wheel built hours earlier. `--refresh`, `--refresh-package`, `--reinstall` and `uv cache clean` all fail to evict it; only `--no-cache` does, at the cost of a full C++ rebuild (about 50s against 2s cached). A gate that can report a pass for deleted code is not a gate.

- **Several web dialog fields had no accessible name.** The goal-seek, sweep, chart and sheet dialogs labelled their inputs with a visually adjacent `<span>`, which is not an accessible name, so a screen reader announced a row of unnamed text boxes; the in-cell editor was unnamed too. Fifteen inputs gained `aria-label`s, the cell editor's naming the cell being edited. The radio and checkbox controls already wrapped their inputs in a `<label>` and were left alone. 3 new tests.

### Documentation

- **The web bridge's trust model is written down.** `Api.open_file` and `Api.save` take any path the caller passes, which a security review flagged as unenforced. Enforcing a permitted-directory policy would break the feature -- a spreadsheet saving where the user chose is the point -- so the module docstring now records what the freedom actually rests on: the window is created from an inlined HTML string rather than a URL, so the view never navigates and loads no remote code, and cell contents render as escaped React text nodes. It also names what would invalidate that: pointing the window at a URL, allowing remote assets, or rendering cell content as HTML would turn the bridge into an arbitrary local file read/write primitive and would need a path policy first.

### Known limitations

- **The web grid still lacks ARIA grid semantics.** The cell layer renders only non-empty cells as absolutely positioned siblings, with no row containers, and the ARIA grid pattern requires `role="row"` between the grid and its cells. Adding `role="gridcell"` to positioned siblings would be invalid ARIA and would report a broken grid to assistive technology rather than no grid at all, so this needs the virtualized renderer restructured into rows and is left as its own piece of work.

## [0.3.3]

### Added

- **A documentation site, and the end of the 585-line README.** `make docs` builds an MkDocs site (Material theme, `mkdocs.yml` at the root) from `docs/`; `make docs-serve` previews it with live reload, `make docs-deploy` publishes it to `gh-pages`, `make docs-clean` removes the build. The README had been the user manual and had grown past the length anyone reads in a scroll: install, tour, formulas, three-mode semantics, the entire optimization chapter with sensitivity and sweeps, formatting, import/export, the file format, config, and a command reference, in one file with in-page anchors doing the work of navigation. Those are now pages -- `index`, `install`, `tour`, `desktop`, `guide/{modes,formulas,sheets,optimization,goal-seek,formatting,import-export,config}`, `reference/{commands,file-format,limitations}` -- and the README is a ~110-line landing page that links to them. Nothing is documented twice: the prose moved rather than being copied, which is the only version of this split that does not immediately start drifting.

  The seven design notes stay flat at the top of `docs/` and are grouped by the nav instead of being moved into a subdirectory. CHANGELOG, TODO, and source comments cite them by repo-relative path (`docs/topological.md`, `docs/web.md`, and so on) in dozens of places, most of it history that should not be rewritten to tidy a directory listing. The changelog is pulled into the site by a pymdownx snippet include rather than copied under `docs/`.

  `reference/api/` is generated from the docstrings by mkdocstrings, covering `engine`, `formula`, `opt`, `goalseek`, `config`, and `sandbox`. `tui/`, `web/`, and the ~5000-line `libs/xlsx.py` are deliberately excluded: the first two are internal to their frontends, and a wall of one-line signatures describes the function library far worse than `docs/function_coverage.md` already does. Because mkdocstrings reads the sources statically through griffe, building the docs needs neither the compiled `_core`/`_opt` extensions nor an importable install.

  `tests/test_docs_conformance.py` moved with the prose. It parses the manual for every `:` command and every key and asserts the dispatcher implements each one, and vice versa -- the guard that exists because the `u`/`Ctrl-R` undo bug shipped out of exactly that drift -- so trimming the README would have quietly gutted it. It now reads README plus `docs/index|install|tour|desktop.md`, `docs/guide/*.md`, and `docs/reference/*.md`, globbed so a new page is covered the moment it lands. Design notes, the changelog, and the generated API pages are excluded: a command named in a proposal or a release note is not a promise to the user. The retargeted parsers were diffed against the old README's and extract exactly the same sets -- no command, plain key, or Ctrl binding gained or lost -- which is the evidence that the split dropped nothing the tests were watching.

  The site builds under `--strict`, so a broken cross-reference fails rather than shipping. That caught two on the first run. Docs dependencies live in a `docs` dependency group rather than `dev` -- `uv run --group docs` pulls them only when a docs target runs, keeping them out of the test and QA path -- and `mkdocs` is capped below 2.0, which Material's own release notes say removes the plugin system that mkdocstrings, search, and the theme all depend on. Nothing in CI publishes: `docs-deploy` commits and pushes, and that stays a deliberate manual step.

### Fixed

- **Resizing a column in the web frontend now marks the workbook unsaved.** Column widths are per-sheet state the workbook carries -- `Api.set_col_width` ends in `_touch()` and its docstring says so -- but the drag path in `Grid.tsx` persisted the width through `guard`, which only routes bridge rejections to the status channel, instead of `mutate`, which additionally tells the app the workbook changed. So the width was saved into the model and the dirty marker stayed clear: resize a column, see no unsaved indicator, close, and the close-confirmation never fires on a change that was real. The command-palette route to the same operation had always called `touched()` on success, which is why this only ever reproduced by dragging. 1 new `Grid` test, driving a real mousedown/mousemove/mouseup on the resize handle and asserting both the notification and the persisted width; it was checked against the unfixed code.

### Changed

- **`make docs` no longer points at a Sphinx build that never existed.** The target ran `sphinx-build -b html docs/ docs/_build/html`, but `sphinx` was not in any dependency group and `docs/` held no `conf.py`, no `index.rst`, and no toctree -- so the target had never once worked, and adding the dependency would only have installed a builder for a documentation tree that was not there. It is now the MkDocs build described above.

- **Ruff's project config excludes `thirdparty/`.** The Make and CI commands scope Ruff to the owned paths (`src/`, `tests/`, `scripts/`), so the vendored HiGHS and OpenXLSX checkouts were never linted there -- but a bare `uv run ruff check`, which is what an editor integration and a new contributor both run, reported 110 errors from HiGHS's Python example scripts. Config that only tells the truth when invoked through the Makefile is a trap; `[tool.ruff]` now carries the exclusion itself.

## [0.3.2]

### Added

- **`make web-drive` -- a driver that runs the real web app and screenshots it.** Both automated layers guarding the web frontend run against a substitute: vitest in jsdom, which does no layout and reports `scrollTop` as a permanent zero, and the Chromium bundle suite against a mocked bridge. Neither can answer "does it actually sit where it should, in the production webview". `scripts/drive_web.py` mirrors `web.run()` -- same window, same real `Api` over a real workbook -- but hands `webview.start` a driver thread that drives the live webview through `evaluate_js` and captures the screen at each step. It is not a test and is excluded from `make qa`: it needs a display and is not deterministic enough to gate a build. Two checks ship with it, `CHECK=sheets` and `CHECK=solve`, both written while verifying the fixes below.

  The reason it is committed rather than thrown away is its header. Scripting this particular UI has four non-obvious traps, each of which reads as an app bug until you find it: keydowns dispatched in one synchronous loop all read the same pre-render state, so only the last appears to take; Radix's Select and Menubar ignore synthesized pointer sequences and must be driven by keyboard; Radix mounts dropdown content in a portal a tick after the trigger fires, so a typeahead sent too early is dropped silently; and React ignores a plain `input.value = x`. `scripts/` joins `make lint` and `make format`, since a script outside the quality gate is the liability `docs/web.md` already complains about elsewhere. It is not under `make typecheck`, which would mostly be arguing with the pywebview stubs.

### Fixed

- **Switching sheets in the web frontend no longer throws away where you were.** The grid is remounted per sheet, and a remount reset the cursor, the selection and the scroll offset to A1 -- so returning to a sheet you were working three hundred rows down landed you at the top of it. The remount stays, because it is what makes mount the moment the incoming sheet's column widths are known and what keeps the outgoing sheet's cells from being painted under the new sheet's addresses; the view state is carried across it instead, stashed per sheet by the app.

  Keyed by sheet name rather than tab index, since an index does not identify a sheet across a reorder, and prefixed with the filename so a newly-opened workbook cannot inherit the previous one's positions. Two ordering details are structural: the scroll offset is restored before the mount effect that focuses the grid (focusing a container the browser considers scrolled-away scrolls it back), and the fetch position is seeded from the same state, so the first viewport request asks for the restored rows rather than row 0. 5 new tests -- 3 on `Grid`, 1 on `App`, 1 in the Chromium bundle suite, that last one because jsdom does no layout and its `scrollTop` is a permanent zero. All five were checked against the unfixed code.

- **A solve no longer follows the user to another sheet.** The marks a solve paints onto the grid -- objective, decision cells, binding constraints and their shadow prices -- were cleared by an edit but not by a sheet change. They are *addressed* in A1 and *painted* by position, and an A1 reference names a different cell on every sheet, so a tab switch did not merely show a stale result: it put the previous sheet's shadow prices on cells that had nothing to do with the model, hover text included. The rule was already right and only its second trigger was missing; both now clear through one function, keyed on workbook and sheet, so opening a different workbook clears them too. 1 new `App` test. Pre-existing since the annotation layer landed, and found by the view-state work above rather than caused by it.

## [0.3.1]

### Fixed

- **Named ranges now follow their cells across insert and delete.** `_shiftrefs` rewrote references written in cell *text* on a structural edit but nothing moved the rectangles held in `g.names`, so a name kept pointing at the coordinates it had before the edit: `Data = A2:A3`, insert a row above it, and `=SUM(Data)` silently returns the wrong number with no error to notice it by -- the worst failure mode available, and the reason `TODO.md` listed this as a hard prerequisite for structural editing in any frontend. A new `Grid._shift_names` is the sibling of `_shiftrefs` and is called from all four of `insertrow`/`insertcol`/`deleterow`/`deletecol`. The rules match a spreadsheet's: a line inserted above a range moves it, one inserted inside grows it, deletes mirror both. A delete that consumes every line a range covers drops the name, so a formula using it fails as an unknown name -- visible -- rather than resolving to a rectangle that no longer means anything; Excel shows `#REF!` here, and the difference is the error text, not the outcome. Only names resolving against the edited sheet move: a sheet-qualified name bound elsewhere is untouched, and a sheet-agnostic one follows the active sheet because that is where it resolves. The TUI's `:ir`/`:dr`/`:ic`/`:dc` inherit the fix. 9 new tests covering insert and delete above, inside, and below a range, the collapse case, columns, and both sheet-binding kinds.

  Fixing it exposed a second, narrower bug: PYTHON mode injects named ranges into eval globals that persist across recalcs, and nothing ever *unbound* a name that had gone away. A dropped name therefore kept resolving to the `Vec` injected on the previous pass, so the formula showed a stale answer where EXCEL and HYBRID correctly went to `nan`. `_recalc_python` now unbinds names that no longer exist; `:unname` benefits from the same fix.

- **Keyboard shortcuts no longer reach through a focused text field.** `App.tsx`'s window-level Ctrl/Cmd handler fired regardless of where focus was, so typing a cell reference into the Goal Seek dialog and pressing Ctrl+Z to fix a typo undid the *workbook* instead of the field, and Ctrl+B/I/U reformatted the sheet behind the open dialog. The grid's own editors stop propagation themselves; a dialog cannot, because the listener is on the window. Undo/redo and the format toggles now defer to any focused input, textarea, select, or `contentEditable` host. Open and save deliberately do not -- no text field lays claim to them, and losing Ctrl+S because focus sat in the name box would be its own small bug.

- **Undo history is sheet-aware.** `UndoEntry` recorded cell coordinates but not which sheet they came from, and cell keys are per-sheet -- so undoing after switching tabs restored the old cells into whichever sheet happened to be active, overwriting real data on a sheet the user had never edited. `is_grid` entries were worse, since they `clear_all()` first: an undo taken on the wrong tab wiped it. Every snapshot now records its sheet, and `_apply` switches back to it before restoring, which also puts the user's view where the change they are undoing actually happened. An entry whose sheet has since been deleted is dropped rather than misapplied. Pre-existing in both frontends; reachable far more often now that the web view can add and delete sheets.

### Changed

- **`:` commands moved into a shared, frontend-neutral registry.** Each command used to be implemented twice: as a branch of the TUI's `cmdexec` name dispatch, and again as a `web.Api` method plus a hand-written palette entry, with nothing tying the two together. Behaviour was duplicated, the parity table in `docs/web.md` was kept by hand, and a command added to one frontend was invisible to the other. `gridcalc/commands.py` now holds the operation -- name, aliases, argument specs, and a function over a `Context` -- and both frontends dispatch it by name over one implementation. `tests/test_architecture.py` keeps the module curses-free, as it does for `display.py` / `loader.py` / `undo.py` / `search.py`.

  **The layer is: the view resolves arguments, the registry does the work.** A terminal prompts on the status line or opens a range picker; a GUI opens a field; both then hand the same strings to the same function. Argument *collection* is the part that genuinely cannot be shared, so that is exactly where the split sits. Presentation stays per-frontend too, and deliberately differs: the TUI stops for a keypress on a failure or a query but says nothing after a mutation (the redrawn grid is the feedback), while the web view flashes every message in a status bar that does not block. `Result` carries both a one-line `message` and a `lines` listing so `:names` can be a pager in one frontend and a status line in the other without the *data* being derived twice.

  Fourteen commands moved: `:b`, `:f`, `:gf`, `:ir`, `:ic`, `:dr`, `:dc`, `:name`, `:names`, `:unname`, `:sort`, `:mode`, `:title` (with `:tv`/`:th`/`:tb`/`:tn` as argument-baked shorthands), and `:recalc` -- the last also being what `!` now runs, so the key and the command cannot drift. Commands whose whole body is interaction stay view-owned and that is not a gap: `:e` shells out to `$EDITOR`, `:view` draws a scrollable table, `:sheets` opens a picker, `:q` asks before quitting, `:m`/`:r` run modal range prompts, `:csv`/`:xlsx`/`:pd` prompt for a path. A GUI equivalent of those is a different interaction, not a shared function.

  **The web frontend gained `:sort`, `:mode`, and freeze panes for nothing** -- they were never implemented there, and arrived the moment the registry did, which is the return the refactor was for. `Api` lost seven methods (the four structural edits, three named-range methods, and `recalc`) in favour of `run_command`/`list_commands`; `set_format` and `clear_range` survive as keyboard entry points but now delegate to the shared bodies rather than repeating them. The palette builds its entries *from* `list_commands`, so registering a command needs no TypeScript edit at all.

  **Parity is now a test rather than a table.** Two guards replaced the hand-kept documentation: one fails if a view-owned `cmdexec` branch shadows a registry name (the registry runs first, so such a branch is unreachable and one of the two implementations is a lie), and one fails if the bridge filters the registry on its way to the client, with a vitest counterpart asserting the palette renders one entry per descriptor. Both were checked by deliberately breaking them -- an earlier draft of these tests enumerated the registry on both sides and so could never fail, which is worth noting as the failure mode a conformance test invites.

  Two behaviour changes fell out and are intentional. `:ir`/`:ic` now insert as many lines as the selection spans, matching what the delete side has always done and what the web menu label already promised; inserting one row while three were selected was the odd case out. And `:title` is now documented as a command in its own right, with the four shorthands as aliases.

### Added

- **A Ctrl-K command palette, and the commands that had nowhere else to live.** gridcalc's terminal frontend reaches everything through `:` commands. A GUI cannot inherit that modal line editor, but it should not lose the reach either -- menus only ever justify the *common* commands, which left `:width`, `:name`, `:names`, `:unname`, and `!` with no home in the web view at all. The palette is that home, and the cost of adding one is now a registry entry rather than a bespoke dialog.

  Two pieces make that true. Matching (`lib/commands.ts`) is subsequence-based rather than substring, so `fld` finds `Fill down` -- the reason to type into a palette instead of reading a menu -- with contiguous matches outranking scattered ones and title matches outranking group-name ones. And commands may declare an *argument*: the palette collects the value in a second step through the same input, so `Set column width`, `Define name`, `Delete named range`, `Go to reference`, and `Custom number format` all work without a dialog each. Escape from the argument step returns to the list rather than closing the palette, which has to be handled through Radix's `onEscapeKeyDown` -- Radix listens on the document, so stopping React's synthetic event never reaches it. Commands that cannot act right now (no selection, single sheet) are hidden rather than offered and then failed. Menu-backed commands are registered too: a palette that only knew the obscure half would be a worse menu rather than a faster one.

  Backing it, three new `Api` methods complete named-range management -- `list_names`, `set_name`, `delete_name` -- plus `recalc` for the TUI's `!`. Names are validated the way the TUI validates them (a letter, then letters/digits/underscores) and additionally refused when they read as a cell reference: `B7` as a name would make `=B7` ambiguous, and refusing is better than inventing a precedence rule the user has to learn. Deleting a name leaves formulas using it as visible unknown-name errors rather than rewriting them to a guess. `recalc` deliberately does not dirty the workbook, matching `!` -- asking for the values you already had is not an edit.

- **Find in the web frontend, and search promoted below the view boundary.** The matching itself was already frontend-neutral but lived in `tui/search.py`, so reusing it meant importing the curses view -- the same shape as the `display.py` / `loader.py` / `undo.py` promotions before it. `gridcalc/search.py` now holds `find_matches` (case-insensitive substring over both a cell's source text *and* a formula's computed value, in reading order) and a pure `next_match` that reports where to go rather than moving a cursor, so a client-side selection can be driven from the same code as the TUI's `/` `n` `N`. `tui/search.py` keeps the curses-facing wrappers -- moving the grid cursor, rendering the `[3/12]` indicator -- and `tests/test_architecture.py` now pins the new module curses-free.

  On top of it, `Api.search` and a Ctrl-F find bar: incremental (it lands on the first hit as you type, as an editor's find does), Enter and Shift+Enter step forward and back with wrap, Escape closes and returns focus to the sheet. Searching engine-side is not an optimization but a requirement -- the client only ever holds the *formatted text* of the cells currently scrolled into view, so it cannot find `=SUM(A1:A9)` by its result, or anything at all off-screen. An empty pattern matches nothing rather than everything, since "find nothing" is the useful answer for an empty box. Long result lists are capped at 1000 and say so; `total` always reports the true count, so a capped list never reads as the whole story.

- **Row and column headers select their line.** Clicking a row number or column letter selects the whole line, shift-click extends the run, and dragging across headers sweeps it. This was the gesture the new Insert/Delete Row+Column items were built around and did not have: they act on the selection and label themselves with its span, so without it the only way to delete three rows was dragging across three rows of cells. The selection is an ordinary full-extent rectangle rather than a new "whole line" mode, so stats, clear, format, and the structural edits all understand it without changing. The cursor lands on the near end (A4 for row 4) with the anchor at the far end, matching a spreadsheet: the line is selected, but the *active* cell is the one you would start typing into.

- **The web frontend gets structural edits and sheet management.** The two largest remaining editing-parity gaps against the TUI, and the last permanently-disabled items in the menus. Four `Api` methods -- `insert_rows`, `insert_cols`, `delete_rows`, `delete_cols` -- wrap the ready engine primitives, scoped to the grid's selection so a three-row selection inserts three rows and deletes three; the menu labels count the span (`Delete 3 Rows`) so the item says what it will do. Deletes run bottom-up, as the TUI's `:delrow` does over a selection, since a top-down loop would see indices that had already shifted. Each batch is one `save_grid` snapshot and one recalc: insert and delete rewrite references across the whole sheet, so a rectangle snapshot would not be enough to undo them.

  Four more -- `add_sheet`, `delete_sheet`, `rename_sheet`, `move_sheet` -- expose the sheet operations behind a new Sheet menu, with a small dialog for the two that need a name. `rename_sheet` rewrites formula text referencing the old name and rebuilds the dependency graph before recalculating (graph keys carry sheet identity, so edges pointing at the old name would go stale), matching what `cmd_sheet` does in the TUI. All four return the new tab list alongside `ok`/`error` -- including on failure -- so one round trip both mutates and refreshes the tab strip, and a rejected operation still leaves the client able to redraw. Unlike the TUI's `:sheet add`, adding switches to the new sheet: the user reached for it through the tab strip, so landing on it is what the click meant.

- **Column widths persist with the workbook.** Dragging a column edge in the web view changed a `Map` in React state and nothing else, so the width was lost on save, on reload, and on every sheet switch (the grid remounts per sheet). Widths are now per-sheet workbook state: `Sheet.widths` maps a column index to a pixel width, serialized under an additive `widths` key in each sheet's JSON payload -- omitted when empty, so a workbook never touched by a graphical frontend serializes byte-for-byte as before, and older files load unchanged. Entries that are not in-range integers are dropped on load rather than trusted, since they come from a file the loader does not control.

  Pixels are deliberately *not* the same unit as `Grid.cw`, which is a uniform width in character cells: the curses renderer lays columns out by multiplying that one number (`GW + ci * g.cw`, plus overflow painting that assumes it) and has no notion of a per-column size, so it ignores the new field and `:width` keeps its existing meaning. Making per-column widths work in both frontends would mean rewriting the terminal renderer's column layout, which is a much larger change than the feature warrants. Column insert and delete shift the saved widths along with their columns, so a width stays on the column it was dragged on. The client writes on mouse release rather than per frame -- a drag is dozens of events and each is a round trip into Python.

- **The web frontend asks before discarding unsaved work.** Closing the window silently threw away every unsaved edit -- the dirty state was tracked and displayed, but nothing consulted it, while the TUI's `:q` has always refused on a dirty workbook. `Api._sync_close_guard` arms and disarms pywebview's own `confirm_close` flag as the workbook is edited and saved, and rewrites the window's `quitConfirmation` message so the prompt names the file. A clean workbook closes silently; a dirty one asks.

  The obvious-looking implementation deadlocks, and did: subscribing to the `closing` event and calling `create_confirmation_dialog` from the handler froze the application with no way out but a force quit. `closing` subscribers run synchronously on the UI thread (`Event(window, should_lock=True)`), and that method schedules its dialog *onto* the UI thread and then blocks waiting for it -- so the thread ends up waiting on work only it can run. Setting the flag hands the asking back to the toolkit, which does it on the right thread, and works across backends rather than only the one it was written against. Three regression tests pin it: one fails if the guard opens a dialog itself, one parses the module and fails on any attribute access to `closing` or `create_confirmation_dialog`, and one asserts `confirm_close` really is a settable attribute of a live `Window` -- mocking a window is exactly what let the broken version look correct.

- **A sheet-tab strip and an interactive `:sheets` picker.** A multi-sheet workbook previously advertised itself only through the status bar's `Sheet!A1` cell-reference prefix -- easy to miss, and it named just the active sheet. The bottom line (already reserved for transient messages, since the grid only ever draws rows `3..LINES-2`) now carries a tab strip whenever a workbook has more than one sheet: every sheet name in order, the active one reverse-highlighted against the blue chrome, and a right-aligned `i/n` position counter. The strip's mere presence is the "this is a multi-sheet workbook" signal -- a single-sheet workbook leaves that line clear, so its chrome is byte-for-byte unchanged. When the names overflow the terminal width the strip scrolls to keep the active tab visible. Drawn by `_draw_sheet_tabs` at the tail of `render.draw`; the existing status-bar prefix is retained, not replaced.

  `:sheets` (distinct from the existing `:sheet`) opens a full-screen picker positioned on the active sheet: `j`/`k` or the arrow keys move, `g`/`G` jump to first/last, Enter switches via `set_active`, and Esc/`q` cancels leaving the active sheet untouched. A single-sheet workbook has nothing to choose, so it just reports the lone sheet. The picker is backed by a new generic `select_from_list` helper in `tui/widgets.py` (a single-choice sibling of the existing `pager`), so later commands can reuse it. 4 new tests in `test_tui.py` (picker switch/cancel/single-sheet, and a `draw` assertion that the strip is absent for one sheet and shows both names plus `1/2` for two).

- **An experimental web-frontend spike (`gridcalc.web`).** Not the product -- the curses TUI remains the primary interface and gains no dependency. Behind the optional `web` extra, an editable grid runs the headless engine in-process on CPython and renders inside a **pywebview** window, calling Python directly through the `js_api` bridge (no server). All engine<->view logic is a plain-Python `Api` class, unit-tested without a display. This is the chosen GUI direction in `docs/gui.md`; an earlier read-only `imgui_bundle` spike was evaluated first and then removed with its `[gui]` extra, so only one direction is carried forward.

- **Optimization reaches the web frontend: `Solve` and `Goal`.** gridcalc's differentiator -- optimization with spreadsheet semantics -- is the first substantial feature the web spike carries beyond plain editing (`docs/web.md` argues this is the moat, not commodity cell editing). Four `Api` methods wrap the ready engine: `solve_selection` infers an LP/MIP from the current selection (`opt.infer_model`) and solves it; `solve_model` solves an explicit A1 model spec; `goal_seek` wraps `goalseek.seek`; and `opt_sweep` runs a what-if right-hand-side sweep. All translate at the bridge boundary -- A1 refs in and out, the engine's `(col, row)` keys stay internal -- turn `OptError`/`GoalSeekError` into `{ok: false, error}`, wrap applied solves in the shared `UndoManager` (dropping the guard snapshot when nothing was written, so a failed or non-optimal solve leaves no no-op undo step), and map non-finite ranging bounds to `null`, since JSON carries no infinity. A pure LP returns full sensitivity (shadow prices, reduced costs, objective and RHS ranging); a MIP returns none by design, because branch-and-bound duals describe a relaxation and would mislead.

  The client adds a `Solve` button with a max/min selector that opens a floating results panel -- status badge, objective, decision values, and the variable/constraint sensitivity tables, with INFEASIBLE/UNBOUNDED diagnostics naming the offending cells -- and a `Goal` button opening a goal-seek dialog prefilled with the active cell. Keystrokes in any toolbar or dialog field are now guarded (`_inField`), so typing a cell ref no longer leaks into grid navigation. 12 `Api` unit tests in `test_web.py` (a Wyndor LP end-to-end with write-back and sensitivity, infeasibility diagnostics with a clean undo stack, goal-seek solve/undo, a non-mutating sweep) and 6 headless-Chromium tests in `test_web_playwright.py` (the panel's objective and sensitivity render including a null bound shown as `inf`, the goal-seek dialog round-trip, and the field-guard regression).

- **Optimization depth in the web frontend: persisted models, and sensitivity painted onto the sheet.** The web view could solve, but each solve was a throwaway: the model existed only as text in a dialog, and its result only as a table. Both are now first-class. Five `Api` methods expose the workbook's model store (`grid.models`, the same objects the TUI's `:opt def/run/list/undef` uses, persisted under `models` in the JSON): `list_models`, `save_model`, `delete_model`, `run_model`, and `infer_model_spec`. The last is the deliberate non-solving one -- it reports what `solve_selection` *would* build from a block, so the client can prefill a model editor from the sheet's own layout and let the user see and correct the inference before anything is written. `solve_selection` now stores what it inferred as `default`, matching `:opt max` in the TUI, so a block only has to be selected once and is thereafter a re-runnable named object. Model specs are validated at save time but resolved at *run* time, so a model that outlives an edit to the cells it names still lists and reports a useful error when used, rather than being rejected while it was still valid or corrupting the listing.

  The client's Optimize dialog became a workspace: a saved-model dropdown, name/save/delete, `Read from selection` to infer without solving, the full spec fields (bounds, integers, binaries -- previously unreachable from the GUI at all), and an apply toggle for a dry run.

  **The differentiated half is the grid annotation layer.** A solve's result is now painted on the sheet: the objective cell, the decision cells, and -- the part that matters -- each constraint marked binding or slack, with the shadow price, its valid RHS range, and reduced costs in the hover text. The sensitivity tables say the same thing, but a shadow price means considerably more sitting on the constraint row it belongs to than in a column of cell references; which constraints bind, and therefore where the model is actually tight, becomes something read off the layout rather than reconstructed. This is the thing a terminal frontend cannot do, which is the argument `docs/web.md` made for leading with optimization rather than editing parity. Annotations are cleared the moment the grid is edited, because shadow prices describe the sheet as it was solved and leaving them painted after a change would be a lie.

  This also fixed a real gap in the shipped code: an applied solve or goal seek writes decision cells, but neither dialog told the app, so the grid kept rendering pre-solve values until something else happened to trigger a refetch. Both now report through a new `touched()` on the workbook hook, which marks the workbook dirty *and* bumps the revision the grid watches. `opt.cells_to_spec` was promoted from `tui/solve.py` down into `opt.py` (the same below-the-view-boundary move as `parse_cells`/`parse_bounds`, with `tui/solve.py` re-importing it under its old private name), since the web `Api` must not import `tui`. 11 new `Api` tests and 21 new client tests, including bundle tests that drive the built artifact in Chromium.

- **A grid command layer, so the web frontend's menus stop lying.** Six Edit menu items -- Cut, Copy, Paste, Delete, Fill Down, Fill Right -- shipped permanently disabled behind a "arrives in a later phase" tooltip, while all six had in fact worked from the keyboard since the grid landed. The cause was structural rather than cosmetic: `Grid` owned cursor, selection, clipboard and fill entirely in component-local state and exposed only `onSelectionChange` upward, so nothing outside the grid could act on the grid. `Grid` now publishes a `GridHandle` (`copy`/`cut`/`paste`/`clear`/`fillDown`/`fillRight`/`edit`/`goto`/`focus`) through a React 19 `ref` prop, and the menu drives those same commands -- a menu item and its shortcut can no longer drift apart. Cursor and selection deliberately stay inside the grid (they change on every mouse move; lifting them would re-render the whole shell), which is what makes an imperative handle the right layer rather than lifted state.

  Exposing the commands surfaced a latent ordering hazard: the `curRef`/`anchorRef` mirrors only caught up on re-render, so two commands issued in one tick (`goto('A4')` then `copy()`) had the second act on the stale cursor. Cursor moves now write through to the refs immediately, which is what "refs mirroring state so async handlers read current values" always claimed to mean. `Data > Sweep` is likewise no longer disabled -- `opt_sweep` had been fully wired through the bridge since the optimization work with no UI to reach it, and now opens a dialog that plots the objective against the swept right-hand side with breakpoints marked (the objective curve is piecewise linear and its slope is the shadow price, so the breakpoints are the interesting part). The only items still disabled are the structural edits (insert/delete row and column), which genuinely have no `Api` method; the tooltip now says so.

- **An error channel: failed bridge calls are reported instead of vanishing.** Every call into the pywebview bridge is a marshalled Python call that can reject, and the client awaited them bare -- a raising `set_cell` or `clear_range` became an unhandled rejection and the user was left looking at a silently stale grid. Both the grid and the workbook hook now route calls through a `guard` that turns a rejection into a user-visible message; the status line distinguishes errors from confirmations (and holds them longer), carries `role="status"` / `aria-live` so a failure is not a purely visual event, and a window-level `unhandledrejection` listener catches whatever still escapes. A React `ErrorBoundary` sits above the app, because a render crash inside a webview is otherwise invisible -- there is no devtools console the user will open. Failed opens and saves now report the engine's own error text rather than a generic "save failed".

- **Unsaved-change tracking, selection statistics, and an editable formula bar.** `Api` gained `_touch`, the single place every mutating method routes its result through: it marks the window title with a trailing `*`, keeps the engine's own `dirty` flag in step, and rides the state back to the client on the call that caused it, so no extra round trip is needed. A freshly loaded workbook is normalized to clean (the demo grid builds itself with `setcell` and so arrived pre-dirty), and an undo or redo against an empty history is explicitly a no-op that does *not* dirty the workbook. `Api.stats` aggregates a rectangle (count, numeric count, sum, avg, min, max) for the new status bar -- computed engine-side because the client only ever receives cells as formatted text, and only those currently scrolled into view. The formula bar and name box became real inputs: typing a reference in the name box jumps there, and the formula bar edits the active cell as an alternative to the in-cell editor, sharing one edit session (including formula point mode) so a formula can be written in whichever the user reaches for.

- **`set_global_format` is undoable.** Changing the workbook's default number format touches no cell, so `save_region` had nothing to snapshot and undo silently skipped a user-visible change. `UndoEntry` now carries the grid-level default format, recorded by every snapshot and restored on undo/redo, plus a new `UndoManager.save_global` for a change that is *only* grid-level state. The TUI inherits the same fix for `:gformat`.

### Changed

- **The web frontend's TypeScript/React layer joined the quality gate.** `make qa` was `lint typecheck test format` -- all Python -- while pytest's `addopts` excluded the `browser` marker, so the entire client could break without any gate noticing. That is exactly the failure mode `docs/web.md` §5c warned about for the old inline HTML string: the Vite build fixed the tooling but nothing had been wired into the gate. `make qa` now also runs `make web-qa` (`tsc --noEmit` plus the vitest suite), which skips cleanly rather than failing when Node is absent or the frontend has never been installed -- the web extra is optional and the curses TUI must stay buildable without it.

- **Cell display formatting extracted to a frontend-neutral `gridcalc/display.py`.** Groundwork for a future non-curses frontend, per the prerequisite in `docs/gui.md`: `fmtcell`, `cell_clip_value`, and the number-format helpers (`fmt_float` and friends) moved out of `tui/format.py` into a package-level `display.py` that imports only the engine. The functions were pure and curses-free already, but living under `tui/` meant importing them ran `tui/__init__.py`, which imports `curses` -- so no non-terminal view could reuse them. They now sit below the view boundary; a GUI (ImGui/Qt/web) can format cells without a terminal dependency. No behaviour change -- the code moved verbatim, the public `from gridcalc.tui import fmtcell` re-export still works, and internal callers (`render`, `undo`) now source it from `..display`.

  `tests/test_architecture.py` was extended to hold the new module to the same layering contract as the rest of the core: `display.py` is added to the static curses-free check (`CORE_MODULES`), to the "importing the core loads no curses" subprocess check (`CORE_IMPORTS`), and is required by the meta-test that every non-view module be classified -- so the guarantee can't silently regress. The solver-report formatters (`format_sensitivity`, `format_conflict`, `format_unbounded`, `format_sweep`, `sensitivity_block`) deliberately stayed in `tui/format.py`: they emit `list[str]` and status-bar strings shaped for the pager, which is TUI presentation a GUI would render differently. Undo and selection likewise stay put for now -- reusable in principle, but moving them is a larger separate step the prerequisite does not require.

- **Workbook loading and undo/redo promoted below the view boundary, alongside `display.py`.** The frontend-neutral extraction continued so the web frontend could reuse them rather than reimplement them. Workbook loading moved into a package-level `gridcalc/loader.py` (`load_workbook`, `demo_grid`), and the undo/redo history (`UndoManager`, `UndoEntry`, `UNDO_MAX`) moved out of `tui/undo.py` into `gridcalc/undo.py`. Both import only the engine (loader also `sandbox`), so a non-curses frontend can open files and offer undo without a terminal dependency. `load_workbook` reads `.json` (formulas-only -- a frontend never executes an embedded code block merely to open a file), `.xlsx`, and `.csv`, by extension. The curses TUI is unchanged: `tui/undo.py` now re-exports `UndoManager`/`UndoEntry`/`UNDO_MAX` from the new home so every existing `from .undo import UndoManager` / `from gridcalc.tui import UndoManager` importer keeps working, and the cell `Clipboard` (OS-clipboard interchange) deliberately stays in `tui/` because it is view-facing. `tests/test_architecture.py` holds both new modules to the same curses-free contract as the rest of the core (`CORE_MODULES`, `CORE_IMPORTS`, and the "every non-view module is classified" meta-test).

- **Cell-list / bounds spec parsing promoted from `tui/solve.py` into `opt.py`.** The prerequisite for the web optimization surface, following the same below-the-view-boundary pattern as `display.py` / `loader.py` / `undo.py`: `parse_cells` (`A1:B3` / `A1,A2,B5` -> `(col, row)` coordinates) and `parse_bounds` (`A1=lo:hi`) moved into `opt.py` so a frontend can name a model's cells without re-implementing the parsers or importing from `tui`. The curses TUI is unchanged -- `tui/solve.py` re-imports them under their old private names, and the `gridcalc.tui` re-exports now point at `opt` so the existing `from gridcalc.tui import _parse_cells` importers and tests keep working. `UndoManager` also gained `discard_last`, which drops the most recent snapshot when the mutation it guarded did not happen -- used by the web solve path so a raised or non-optimal solve leaves the undo history untouched.

## [0.3.0]

### Added

- **xlsx import now brings in defined names (named ranges), including cross-sheet ones.** A workbook's `<definedNames>` -- e.g. `SalesData = Data!$B$2:$B$4` -- previously vanished on import, so `=SUM(SalesData)` came back `#NAME?`. They now import as gridcalc named ranges and resolve. OpenXLSX exposes no public defined-names API, so the names are read straight from the xlsx zip's `xl/workbook.xml` in pure Python -- no C++ rebuild. Only simple single-area cell/range targets import; constants, formula-valued names, multi-area unions, and built-in `_xlnm.*` names are skipped.

  This required a real model change: `NamedRange` gained a `sheet` qualifier (it was sheet-agnostic, resolving against whichever sheet the referencing formula sat on), so an imported name like `Data!$B$2:$B$4` resolves to the *right* sheet even when used from another. The qualifier threads through `_build_named_ranges` (into the `CellRef`/`RangeRef` `sheet` field), the PYTHON-mode named-range injection, and JSON persistence -- a sheet-qualified name serialises as `Sheet!A1:B3` while a bare `A1:B3` stays sheet-agnostic, so old workbooks round-trip unchanged. Cross-sheet named ranges are now expressible generally, not just via import. `INDIRECT`-style dynamic names are not affected; this is static defined names only.

- **A reference value type, and the functions that need it: `OFFSET`, `FORMULATEXT`, `AREAS`, `LOOKUP`.** A formula value can now be a *location* (`Reference`) distinct from the value(s) it points at -- the last of the four architectural lifts the coverage audit called out (2D result type, lexical scope, cell spill, and this reference value type), leaving `INDIRECT`, external I/O, and cube/OLAP as the only deliberately-out-of-scope families. `OFFSET(reference, rows, cols, [height], [width])` returns a `Reference`; anywhere a plain value is expected — a normal function argument, an arithmetic operand, a formula's result — it materialises (`_deref`) to a scalar (1x1) or a `Vec`. `_deref` is a no-op for every value that is not a `Reference`, so formulas that never touch `OFFSET` are completely unaffected (all 1604 prior tests pass unchanged).

  This makes `OFFSET` compose the way Excel's does: `=SUM(OFFSET(A1,0,0,10,1))` sums a dynamically-sized range, `=OFFSET(A1,2,0)+1` reads a shifted cell, `=INDEX(OFFSET(...),3)` indexes it, `=OFFSET(A1,0,0,3,1)*2` even spills, and `=IFERROR(OFFSET(...),x)` catches an off-sheet `#REF!`. The reference-aware functions consume a `Reference` raw rather than a materialised value: `ROW`/`COLUMN`/`ROWS`/`COLUMNS`/`ISREF` were refactored onto a shared `Env.resolve_ref` (which resolves a cell ref, range ref, named range, or a nested reference-returning call), so `=ROWS(OFFSET(A1,0,0,5,1))` is 5. `FORMULATEXT(ref)` returns the referenced cell's formula text (tracked as a dependency, so it updates when that formula is edited); `AREAS(ref)` is 1 (union references are not expressible in this grammar). `OFFSET` is volatile — its read set depends on runtime offsets, so a change to any cell it reads recomputes it, matching Excel.

  `LOOKUP` (vector and array forms) is included in the same batch though it returns a value rather than a reference: it finds the largest entry `<= lookup_value` in an assumed-ascending vector and returns the aligned result. `INDIRECT` remains deliberately unimplemented — a string-built reference defeats the static dependency analysis the topological recalc depends on. 21 new tests in `TestReferenceFunctions`.

- **`FREQUENCY`.** `=FREQUENCY(data_array, bins_array)` returns a vertical array of counts of how many data values fall into each bin interval: element 0 counts values `<= bins[0]`, element *i* counts `bins[i-1] < x <= bins[i]`, and the final (bins + 1)th element counts values above the last bin. Non-numeric entries in either argument are ignored, an empty `bins_array` counts all data, and the counts sum to the data size. It was the last function blocked on the 2D-aware result type; with spill it lays its result column out down the sheet (`=SUM(D1#)` recovers the data size). Verified against Microsoft's documented example. 8 new tests in `TestFrequency`.

- **Dynamic-array cell spill (engine core).** A formula whose result is a multi-cell array now spills into neighbouring cells instead of being trapped in one cell: `=SEQUENCE(3)` in A1 fills A1:A3, `=SORT(A1:A3)` lays its result out where you can read each element, and 2D results (`=SEQUENCE(2,3)`) fill a rectangle. The anchor keeps the formula and the whole array; the extra values materialise as a new `SPILL` cell type owned by the anchor (`spill_parent`), and the anchor records its rectangle (`spill_shape`).

  **Read semantics follow Excel.** A bare `=A1` reads the anchor's top-left *scalar*; the whole array is reached with the new spill-range operator **`A1#`** (`=SUM(A1#)`). This is what lets a range that overlaps a spill — `=SUM(A1:A3)` — sum each cell once instead of double-counting the anchor's array against the materialised cells. `A1#` is a new lexer token (`#`, disambiguated from `#DIV/0!`-style error literals), a `SpillRef` AST node, and a dependency on the anchor so consumers recompute when the array changes. Confirmed safe by a survey of the suite: nothing cross-cell relied on the previous "reading an array cell yields the whole Vec" behaviour, and all 1556 prior tests pass unchanged.

  **`#SPILL!`** when the target rectangle is blocked by a foreign non-empty cell or would run off the sheet. Blocked anchors are tracked so that clearing whatever blocked them re-attempts the spill (a blocked anchor has no dependency on the cell blocking it, so any edit re-checks the — normally empty — blocked set). Typing into a spill cell turns it into a real cell and sends its anchor to `#SPILL!`, matching Excel.

  **Recalc is a bounded fixpoint.** Spill shape is only known after a formula evaluates, so a spill can create or destroy cells whose consumers were not in the current topological pass. `recalc` re-runs the pass over the changed spill positions until the topology stabilises (bounded like the PYTHON fixpoint engine); the common case — nothing spilled — is a single pass, so there is no regression. Spill cells carry a dependency edge to their anchor, so in steady state a consumer of a spilled cell is found and ordered normally. Structural edits (row/col insert/delete/swap) drop all spill cells up front and let the following recalc rebuild them, rather than shifting spill ownership in place.

  **Persistence** saves only the anchor formula; spill cells are rebuilt when the anchor recomputes on load. Value-only exports (CSV) include the spilled values as a flat grid; xlsx re-spills from the formula. 30 new tests in `test_spill.py`, plus lexer/parser coverage for `A1#`.

  **TUI.** A spilling anchor and the cells it painted share one subtle cyan tint (`CP_SPILL`), so a dynamic-array result reads as a single cohesive block; a blocked `#SPILL!` anchor renders red like any error. The anchor now shows its own top-left scalar rather than the `1[n]` array badge (the badge is retained for PYTHON mode, where arrays live in one cell and do not spill). The status bar names a spilled cell's origin (`(spill from A1)`) and explains a `#SPILL!` (`spill range blocked -- clear the target cells`). 5 new `MockStdscr` tests plus one real-curses PTY test.

- **`LAMBDA` and the lexical-scope higher-order functions (`MAP`, `REDUCE`, `SCAN`, `BYROW`, `BYCOL`, `MAKEARRAY`).** `LET` shipped in 0.2.0 but `LAMBDA` was deferred because it needs a first-class function value; that value now exists. `LAMBDA(param..., calculation)` evaluates to a `LambdaValue` -- a closure that snapshots the local scope stack where it was defined, so it closes over enclosing `LET` bindings. Calling it swaps that captured stack in for the body's evaluation and restores the caller's in a `finally`, which keeps lexical scoping and re-entrancy both correct; `refs_used` and the range cache stay on the shared `Env`, so a cell read inside a lambda body is a live dependency and edits to that cell recompute the consumer (a test asserts this).

  Three ways to reach a lambda, all supported: direct application `LAMBDA(x, x+1)(5)`, a `LET`-bound name used as a function `LET(inc, LAMBDA(x,x+1), inc(41))`, and as the higher-order argument to `MAP`/`REDUCE`/`SCAN`/`BYROW`/`BYCOL`/`MAKEARRAY`. Direct application required the one grammar change: a new `Apply` AST node and a postfix-call layer in the parser (`_postfix`), since a trailing `(...)` after any primary now applies the preceding expression rather than being a syntax error. `Apply` was threaded through every exhaustive AST walker -- dependency extraction (`deps._walk` and `has_dynamic_refs`) and, importantly, `engine._ast_has_pycall`, the HYBRID-mode security check: a `py.*` call hidden inside a directly-applied lambda body would otherwise have gone undetected.

  `LambdaValue` is a plain Python callable, so the six higher-order functions are ordinary builtins that just call it -- `MAP` element-wise across N equally-shaped arrays (preserving array1's shape, `#N/A` on a length mismatch), `REDUCE`/`SCAN` folding an accumulator (SCAN keeping the running series), `BYROW`/`BYCOL` passing each row/column as a 1D `Vec`, `MAKEARRAY` building a grid from 1-based `(row, col)` indices. `LET`/`LAMBDA` stay in the evaluator (their arguments are declarations, not eager values); the rest are registered in `BUILTINS`.

  Two limits, stated rather than hidden. **Recursion is not supported**: Excel recurses through a Name-Manager `LAMBDA` (a global name), but gridcalc's named ranges model only cell references, and more fundamentally `IF` here is an eager builtin that evaluates both branches, so a self-referential lambda cannot terminate. The evaluator resolves a syntactic named `LAMBDA` dynamically on each call -- so recursion would work the moment a lazy `IF` and Name-Manager lambdas exist -- but neither does today. **No spill**: a lambda that returns an array is held in one cell and consumed via `INDEX`/`SUM`, like the other dynamic-array functions. 23 new tests in `TestLambda`, 4 in `TestParseApply`.

- **Excel function coverage: complex numbers, numeral conversion, unit conversion, and the fringe/finance fill-ins (~68 new functions).** Three batches over `libs/xlsx.py`, taking the registered `BUILTINS` count from ~325 to 394 (~400 Excel-callable names counting engine aggregates). Every function was checked against Microsoft's published worked examples, and where an inverse or a round-trip exists it is asserted directly -- a stronger oracle than a single rounded reference value.

  - **Complex numbers (26).** `COMPLEX` plus the `IM*` family (`IMSUM`/`IMSUB`/`IMPRODUCT`/`IMDIV`/`IMPOWER`/`IMSQRT`/`IMEXP`/`IMLN`/`IMLOG2`/`IMLOG10`/`IMSIN`/`IMCOS`/`IMTAN`/`IMSINH`/`IMCOSH`/`IMSEC`/`IMCSC`/`IMCOT`/`IMSECH`/`IMCSCH`/`IMABS`/`IMARGUMENT`/`IMCONJUGATE`/`IMREAL`/`IMAGINARY`). Excel encodes a complex number as text (`"3+4i"`); the work is a parser/formatter around Python's `complex`/`cmath`. Results emit the `i` suffix (Excel's default); `j`-suffix propagation from inputs is not tracked. Number formatting matches Excel's integer-vs-decimal rule via `%.15g`.

  - **Numeral + engineering + date fill-ins (12).** `ROMAN` (classic form; concise forms 1-4 accepted but return classic), `ARABIC`, `BASE`, `DECIMAL`; `DELTA`, `GESTEP`; `NETWORKDAYS.INTL`, `WORKDAY.INTL` (weekend codes 1-7/11-17 and 7-char Mon-Sun masks, holiday lists); `FISHER`, `FISHERINV`, `TRIMMEAN`, `PEARSON` (alias of `CORREL`).

  - **Bond/Treasury finance (27).** The coupon schedule is generated backwards from maturity with end-of-month awareness, driving `COUPPCD`/`COUPNCD`/`COUPNUM`/`COUPDAYBS`/`COUPDAYS`/`COUPDAYSNC` and the coupon-period math in `PRICE`/`YIELD`/`DURATION`/`MDURATION`. `DURATION` computes its fractional-period offset from coupon day-counts (`DSC/E - 1`) rather than `YEARFRAC`, because this library's actual/actual `YEARFRAC` is an average-year-length approximation that diverges from Excel; the coupon-based form reproduces Excel's basis-1 example exactly. `YIELD`/`YIELDMAT` invert `PRICE`/`PRICEMAT` by bracketing bisection. `PRICE` switches to simple interest for the final stub period (`COUPNUM == 1`), matching Excel. Also `DISC`/`PRICEDISC`/`YIELDDISC`/`ACCRINT`/`ACCRINTM`/`RECEIVED`/`INTRATE`, the T-bills (`TBILLEQ`/`TBILLPRICE`/`TBILLYIELD`), and `DOLLARDE`/`DOLLARFR`/`RRI`/`PDURATION`/`ISPMT`. `ACCRINT`'s actual/actual quasi-coupon refinement is not modelled (exact for the 30/360 and actual/360-365 bases).

  - **`CONVERT` + last fringe stats (3).** `CONVERT` covers all thirteen Excel unit categories with SI decimal prefixes and binary prefixes for `bit`/`byte`; a prefix is tried only when the whole abbreviation is not itself a unit, so standalone units win their letter collisions (`min` = minute, `mi` = mile, `d` = day), and a prefix on a non-metric unit (`kft`) is refused with `#N/A` as Excel does. Temperature is handled separately for its offset conversions. `SKEW.P` (population skewness) and `F.TEST` (two-tailed variance test, reusing the existing F-distribution CDF). `Z.TEST.RT` from the coverage audit was **not** added -- it is not a real Excel function; `Z.TEST` is already right-tailed by default.

  The gap analysis in `docs/function_coverage.md` was also corrected: it listed the 2D-aware return types (`TRANSPOSE`/`LINEST`/`HSTACK`/...) as an unbuilt architectural blocker, but that lift had already landed on `Vec.cols`. The mechanical batches are now exhausted; what remains is architectural (cell spill, a reference value type, lexical scope). ~150 new tests across `TestComplexNumbers`, `TestNumeralConversion`, `TestBond*`, `TestConvert`, and others in `test_libs.py`.

- **Separable quadratic objectives, with no second solver.** Objectives may now contain squared decision variables (`=(A1-3)*(A1-3)`, `=A1^2+A2^2`, `=2*A1^2+3*A1`), covering least-squares fitting, quadratic cost curves, and target-tracking.

  lp_solve is LP/MIP only, and the obvious route -- vendoring a QP solver such as OSQP -- was **not** taken. It would add a second vendored C library with its own cross-platform wheel-build risk, and mixing OSQP's Apache-2.0 with lp_solve's LGPL in one distributed artefact is a licensing decision that belongs to the project owner rather than to an implementation choice. Instead the existing backend is reused: a convex function is the upper envelope of its tangents, so `x^2` becomes an auxiliary column `z` constrained by a fan of tangent lines `z >= 2*a*x - a^2`, and the model stays an LP. The tangent direction matters and is why the convexity check exists: only when the objective drives `z` *downward* (minimising with a positive coefficient, maximising with a negative one) does `z` settle onto the envelope. With the wrong sign the solver pushes `z` to its bound and returns a confident answer to a different problem, so that case is refused rather than approximated.

  Consequences, all reported rather than hidden. The answer is **approximate**, and the status bar states the bound (`(quadratic, within 0.0061)`); the bound is real, and a test asserts the error never exceeds it at 8, 64 and 512 segments. Accuracy is controlled by `quadratic_segments` (default 64) and improves with the square of the count. The **reported objective is the true value at the solved point**, not the relaxation's -- the point is feasible for the real problem, so its objective is achievable, whereas the relaxed value reads slightly better than reality.

  Refused with a message naming the cause: cross terms (`=A1*A2` -- separable only; covariance-style objectives need a real QP), maximising a convex objective or minimising a concave one, squared variables without finite bounds (tangents need a finite interval), and degree 3 or higher. Sensitivity and infeasibility diagnosis are withheld for quadratic models, since the duals belong to the approximating LP and its extra rows are not user constraints -- the same call made for MIPs.

  `NotQuadratic` subclasses `NotLinear` deliberately. Both walkers are the optimizer's sandbox boundary, accepting a closed whitelist of AST nodes so nothing reaching an evaluation path can be a security concern; callers written against that guarantee catch `NotLinear`, and widening the objective walker must not slip past those handlers. 16 new tests in `test_opt.py`.

- **`:opt max|min` over a visual selection infers the model from the block.** The spatial layout of a sheet already encodes the model; requiring it to be retyped as `vars A4:A5 st D4:D6` was asking the user to repeat themselves. Select the block with `v`, type `:opt max`, and the components are classified: a formula rooted in a comparison is a constraint, any other formula is the objective, a plain number is a decision variable, and labels and blanks are ignored.

  Blanks are deliberately not treated as decision variables even though `solve` accepts empty ones -- a selected rectangle is mostly whitespace, and silently promoting every gap to a variable would build a model the user never described. Exactly one non-comparison formula must be present; more than one reports the candidates by name rather than guessing. Cells come back in column-major order, matching how `_parse_cells` expands a typed range, so an inferred model and a typed one produce the same variable ordering.

  The inferred model is stored as `default` before running, like the inline form, so the block only has to be selected once and later `:opt` re-runs it. It is stored as *spec strings* (`"A2:A3"`, collapsing contiguous runs to range syntax) rather than coordinates, so it round-trips through the workbook JSON like any other saved model. Inference lives in `opt.infer_model`, so it is testable without curses. 10 new tests in `test_opt.py`, 9 in `test_tui.py`.

- **Sensitivity results can be written into cells: `:opt sens [<name>] into[!] <cell>`.** The paged report could be read but not used. Written into the grid, the numbers land as NUM cells, so `=G7*100` against a shadow price evaluates to 150 and the analysis becomes part of the sheet's own computation. Layout is fixed and documented, so formulas keep working when the block is refreshed in place.

  The write refuses to overwrite a non-empty cell and names the first one blocking it; `into!` forces, matching `:q!`. The report owns its whole bounding rectangle including the short separator row between the two tables -- checking and clearing only the populated positions would leave a stray value sitting inside the block, reading as report data. One undo step covers the whole write.

- **Parametric right-hand-side sweep via `:opt sweep <cell> <lo>:<hi> [steps] [name]`.** A shadow price answers "what is the next unit worth" and nothing more -- it is valid only inside its ranging interval, so it cannot answer the question users actually have, which is "how much more should I buy". The sweep re-solves across a range and shows where the marginal value changes:

  ```text
  D5 right-hand side from 6 to 24   (* = marginal value changed)
              rhs objective     delta    shadow  status
                6        27        --       2.5
     *          8        30         3       1.5
               18        45         3       1.5

     *         20        45         0         0
               24        45         0         0
  ```

  Read as: capacity is worth 1.5 per unit up to 18 and nothing beyond it.

  Built on a new public `solve(rhs_override={cell: value})`, which substitutes the constant of a constraint for one solve without touching the sheet. That is a useful primitive on its own for one-off what-if questions, and it is what keeps the sweep read-only: each point solves with `apply=False`, so a command that sounds like a question never silently moves the user's decision cells. Only the constant moves -- the constraint's coefficients still come from its formula.

  Points that fail are kept in the series with their status rather than dropped: discovering that a right-hand side is unattainable is a real answer. Breakpoints are flagged only where both the current and previous shadow prices are known, so a gap in the series reads as "not comparable" rather than "changed". `steps` counts intervals, giving `steps + 1` rows spanning the range inclusive.

  Model-spec resolution moved into a shared `_resolve_model` helper so `:opt run`, `:opt sens`, and `:opt sweep` cannot interpret the same saved model differently. 15 new tests in `test_opt.py`, 11 in `test_tui.py`, and a PTY test.

- **Unboundedness diagnosis: an unbounded `:opt` now names the runaway variable.** The mirror of the infeasibility work below, and the last of the three solver outcomes to report only a bare status:

  ```text
  opt: UNBOUNDED  unbounded: A5 -- add an upper bound or a constraint
  ```

  A variable is reported when the constraints allow it to move without limit in whichever direction improves the objective. That is established exactly, by re-solving over the same feasible region with a throwaway objective of just that variable and checking whether *that* problem is unbounded -- at most one solve per contributing variable, on the failure path only. Variables with a zero objective coefficient are skipped: moving them cannot change the objective, so they are not the cause even when they are themselves unbounded, and naming them would send the user to the wrong cell.

  lp_solve offers no help here: `is_unbounded(lp, col)` is the query counterpart to `set_unbounded` and reports whether a column was *declared* free, not which column carries the ray. There is no extreme-ray accessor.

  The first implementation was the textbook big-M approach -- bound the infinite directions with a large artificial box and look for variables pinned against it, at two box sizes to filter out legitimately large optima. It was **wrong**, and is recorded here because the failure mode is not obvious: the box has to be derived from the model's own magnitudes, so a variable whose genuine limit sits far above the largest number in the model (`1e-9*A1 <= 1`, capping A1 at 1e9 among coefficients of order 1) pins against the box and gets reported as a runaway when it is not. The two-scale check does not save it, because the box binds at both scales. Solving for the actual bound has no threshold to misjudge. Both behaviours are pinned by `test_unbounded_ignores_a_variable_capped_far_above_the_model_scale`.

  9 new tests in `test_opt.py`, 10 in `test_tui.py`, and a PTY test.

- **Infeasibility diagnosis: an infeasible `:opt` now names the contradictory constraints.** Previously the status bar said `opt: INFEASIBLE` and stopped, which tells the user their model is broken without giving them anywhere to look. It now reports an irreducible inconsistent subsystem:

  ```text
  opt: INFEASIBLE  conflict: D1, D2 (2 of 5 constraints)
  ```

  The reported set is minimal in both directions: it is still infeasible on its own, and dropping any single member restores feasibility. Both properties are asserted in tests, because "some infeasible subset" is easy and useless -- the value is entirely in the narrowing.

  Implemented as a deletion filter in `opt.py:_irreducible_conflict`: try removing each constraint in turn, and if what remains is still infeasible the constraint was not part of the conflict, so drop it permanently. Costs one solve per constraint, runs only on the failure path, and reuses the already-built matrices rather than re-parsing formulas. Because it tests subsets rather than pairs, a three-way conflict with no contradictory pair (`A1+A2 >= 10`, `A1 <= 2`, `A2 <= 2`) is reported correctly; a pairwise check would find nothing.

  Two subtleties worth recording. The subset test is specifically for `INFEASIBLE`, not for "not `OPTIMAL`" -- dropping a constraint can leave the problem `UNBOUNDED`, which means the feasible region is *non-empty*, so that constraint does belong to the conflict and the looser test would wrongly discard it. And variable bounds are held fixed rather than being candidates for deletion, so a constraint contradicting its variable's bounds is named as the conflict; the bounds are context the user did not type as a cell, the constraint is the thing they can point at. An empty conflict list would mean the bounds alone contradict, which is unreachable today because `lb > ub` is refused before any solve -- the branch is defensive and is documented as such rather than tested as a live path.

  Diagnosis is opt-in at the API (`solve(diagnose=True)`) and always on from the TUI, where the user is already stuck and the extra solves are free at spreadsheet scale. 9 new tests in `test_opt.py`, 8 in `test_tui.py`, and a PTY test that types a contradictory pair into empty cells and asserts the innocent constraints are excluded from the message.

- **Sensitivity analysis via `:opt sens [<name>]`.** The solver already computed dual values and discarded them at the boundary -- `Solution` in `_opt.cpp` carried only `status`, `objective`, and `x`. It now also carries shadow prices, reduced costs, and both ranging arrays, and `:opt sens` renders them as a report. This is the answer to the question a bare optimum cannot address: not "what is the best mix" but "what would change it, and what is a unit of each constraint actually worth".

  ```text
  Constraints   (* = binding)
     cell     shadow       rhs  activity     slack  rhs from  rhs till
     D4            0         4         2         2      -inf       inf
   * D5          1.5        12        12         0         6        18

   * D6            1        18        18         0        12        24
  ```

  Four layers. (1) `_opt.cpp` gained a `sensitivity` parameter, off by default: obtaining duals requires enabling `PRESOLVE_SENSDUALS` *before* the solve, which perturbs lp_solve's presolve, and callers that do not need sensitivity should neither pay for it nor risk the change. After a successful solve it reads `get_ptr_sensitivity_rhs` and `get_ptr_sensitivity_obj`. The `duals` array is one block of length `rows + columns` -- constraint duals first, then per-variable reduced costs -- which is not obvious from the header and was confirmed against lp_solve's own reporting code (`lp_report.c` `REPORT_lp`, which indexes it exactly that way) rather than from documentation.

  (2) `opt.py` assembles the raw arrays into `VarSensitivity` / `ConstraintSensitivity` records keyed by the *sheet cells the user typed*, so a caller can render the report without re-deriving the solver's column ordering. lp_solve's 1e30 infinity sentinel is converted to a real infinity at this boundary; leaking it would render as a meaningless `1e+30`. Bindingness is computed from slack (`|rhs - activity| <= 1e-9`) rather than from a non-zero shadow price, because a degenerate optimum can bind at a price of zero and calling that non-binding would be wrong.

  (3) `tui/format.py:format_sensitivity` renders the two tables as plain lines -- pure and curses-free, so the layout is directly testable. Every line stays under 78 characters: the pager truncates rather than wraps, and a silently clipped number is worse than a narrow column. The binding flag is a leading `*` rather than a trailing word for the same reason -- a trailing label is the first thing lost to truncation.

  (4) `tui/solve.py` dispatches `sens` alongside `run`. The solve still applies its result to the sheet, since the report describes the optimum that was just written; computing it without applying would describe a state the user cannot see. Undo behaves exactly as for `:opt run`.

  **Sensitivity is withheld for integer and binary models.** lp_solve will hand back numbers for a MIP, but a branch-and-bound dual is the dual of one LP relaxation, not of the integer problem -- there is no valid shadow-price reading. `SolveResult.sensitivity` stays `None` and the status line says why, which is better than a report that looks authoritative and is not. 11 new tests in `test_opt.py` (shadow prices checked against the analytically-known duals of the Wyndor Glass LP: 0, 3/2, 1), 11 in `test_tui.py`, and a PTY test driving the report through real curses.

- **Documentation-conformance tests (`tests/test_docs_conformance.py`).** Every `:` command and keybinding the README advertises must exist in the dispatch chain, and every command `cmdexec` accepts must be documented or declared an intentional alias in `UNDOCUMENTED_ALIASES`. This exists because the `u`/`Ctrl-R` bug below was a *documented* behaviour that was simply never implemented, and the curses layer is too thinly covered for a unit test to have caught it. Both chains are read statically via `ast` rather than executed -- dispatching them for real would quit, write files, and spawn `$EDITOR`. The extractors assert on the current `if`/`elif` structure and will need updating if either chain is refactored into a table.

- **Architectural fitness tests (`tests/test_architecture.py`).** The engine is a headless library and the TUI is a view over it; dependencies run one way. That held by habit, and nothing enforced it. Core modules are now checked for imports of `curses` or `gridcalc.tui`, an unclassified new module fails the suite, and a subprocess test asserts that importing the public core does not pull curses into `sys.modules` -- which catches the leak regardless of how it is spelled. `keys.py` is classified as a boundary module: parsing keyspecs is core work `config.py` needs, resolving them to keycodes needs a live curses runtime.

### Changed

- **Third-party licence texts now ship with the wheel.** gridcalc is MIT but statically links vendored lp_solve (LGPL-2.1) and OpenXLSX (BSD-3-Clause), so the binary contains their code. The wheel previously carried only gridcalc's own `LICENSE`, and the lp_solve tree had no licence text at all -- only `License terms: LGPL.` in per-file source headers. Added `thirdparty/lp_solve_5.5/LICENSE.LGPL-2.1.txt`, a `THIRD-PARTY-NOTICES.md` inventory, and extended `license-files` in `pyproject.toml` so all four travel in `dist-info/licenses/`. Verified against a built wheel rather than assumed.

  Also checked and cleared: `thirdparty/lp_solve_5.5/lp_rlp.c` carries a GPL notice, which looked alarming for an MIT project that compiles it into `lpsolve_static`. It is GNU Bison 2.3 output and carries Bison's **special exception** (added in Bison 2.2) permitting distribution of a larger work under terms of your choice. It imposes no GPL obligation on gridcalc. Recorded in `THIRD-PARTY-NOTICES.md` so the next person to notice it does not have to re-derive that.

  The static-linking question under LGPL section 6 is noted but not resolved -- it is a question for the project owner, and one that disappears entirely under the HiGHS migration now scoped in `TODO.md`.

- **The trust-prompt pager moved to `tui/widgets.py` as `pager(stdscr, title, lines)`.** It was general code with a hardcoded "Code block" header living in `commands.py`; `:opt sens` needed the same behaviour, and `commands` imports `solve`, so the dependency could not run that direction. `_view_code_block` is now a four-line call.

### Fixed

- **Trust prompt under-reported cell counts on every v2 workbook.** `sandbox.inspect_file` read cell data from the top-level `"cells"` key only. That key is the v1 layout; since the file format moved to v2 the cells live under `sheets[].cells` (`engine.py:2009`), so the prompt shown before loading an untrusted file reported `Cells: 0 (0 formulas)` for every multi-sheet workbook -- including ones carrying a code block. The code and `requires` detection were unaffected, so the prompt still flagged the actual threat, but a security prompt that displays visibly wrong numbers alongside correct ones erodes the user's reason to read any of it. Counting now walks each entry of `sheets` and falls back to the top-level key only when `sheets` is absent or empty, so v1 files still count correctly. The per-sheet accumulation moved into a `_count_cells` helper; malformed sheet entries (non-dict, or a `cells` value that isn't a list) are skipped rather than raised, matching how the loader itself tolerates partial corruption. Six new tests in `TestJsonInspect` covering v2, v2-with-code-and-requires, v2 styled cells, v1 fallback, an empty `sheets` list, and malformed entries.

- **Writing to an empty cell corrupted every empty cell in the process.** `cells[c][r]` returns a shared `_EMPTY_CELL` placeholder for coordinates that hold no cell, and `solve`'s write-back mutated whatever that expression returned. Decision cells are explicitly allowed to be empty, so `:opt` over a blank decision cell wrote through the singleton -- after which *every* empty cell, in that Grid and in every other Grid in the process, reported the written value. A brand-new `Grid()` came up with its empty cells already showing it. Silent, global, and reachable from documented-supported input.

  `solve` now goes through `Grid._ensure_cell`, which stores a real Cell in the sparse dict. To stop the class recurring, the placeholder is now a `_FrozenCell` whose `__setattr__` raises with a message naming the correct API: the failure is loud and immediate at the offending line instead of silent and global. It is built as a normal `Cell` and re-classed afterwards, so `Cell.__init__` can still populate the slots. Nothing in the existing suite tripped the freeze, which is precisely why the bug survived. 4 new tests in `test_engine.py`.

- **Infinity in a cell crashed the display.** `=1e308*10` overflows to infinity in every mode, and eight formatting sites used `v == int(v) and abs(v) < N`. Python evaluates `int(v)` before the magnitude guard can short-circuit, and `int(float('inf'))` raises OverflowError -- which propagated out of `draw()` and killed the session. NaN was guarded two lines away; infinity was missed. Rendering, clipboard copy, search, CSV export, the object editor, and JSON/xlsx save were all affected.

  Fixed by reordering the guard at every site so the magnitude test short-circuits first, plus an explicit infinity branch in `fmtcell` ahead of the format dispatch -- the `I` and `*` specs call `int()` unconditionally, so a guard inside the dispatch would not have covered them. Infinities now display as `inf` / `-inf`. Found while implementing the sensitivity-into-cells writer, which has to store unbounded ranging values. 13 new tests in `test_tui.py`.

- **A reversed or non-numeric `bounds` clause crashed the TUI.** `:opt ... bounds A1=20:10` tore the session down with an uncaught `ValueError` and lost the user's unsaved sheet. Three separate gaps lined up: `_parse_bound_value` ends in a bare `float(s)`, so `nan` parses happily; `solve` passed the bounds straight through to the `_opt` bridge, which rejects `lb > ub` with `ValueError("lb[j] > ub[j]")` -- naming a column index the user never typed, in an exception type this module's callers have no reason to expect; and `_execute_model` caught only `OptError`, so the `ValueError` escaped, killed curses, and left a dangling `save_grid` entry that made the next `u` a silent no-op.

  `solve` now validates bounds itself and raises `OptError` naming the cell and the offending values (`bounds for A1 are reversed: lower 20 exceeds upper 10`). Equal bounds (`lo == hi`, pinning a variable) and infinite bounds remain valid -- only `lo > hi` and NaN are refused. `_execute_model` additionally catches `ValueError` as defence in depth: the bridge enforces further invariants that way, and a TUI should report an unexpected error rather than destroy an unsaved sheet over it. 5 new tests in `test_opt.py`, 3 in `test_tui.py` (including one asserting the undo stack is left clean).

- **Importing `gridcalc.config` no longer requires curses.** `config.py` imports `keys.py` for keyspec parsing, and `keys.py` imported `curses` at module scope -- so `import gridcalc.config`, a core module with no terminal involvement, pulled the view layer's only hard dependency into every library consumer of the engine, including on platforms where curses is not available at all. Only `resolve_key` and `_scan_keyname` actually touch curses, and `keys.py`'s own docstring already stated that parsing is curses-free; the module-level import contradicted the design it documented. The import is now function-local in those two functions. Found by the new architecture tests on their first run, not by inspection.

- **`u` and `Ctrl-R` now actually undo and redo.** The README documented the vi bindings (`README.md:94`) but `mainloop` only bound `Ctrl-Z` / `Ctrl-Y`, and `u` fell through to the `32 <= ch < 127` printable-character branch -- so pressing `u` on the grid silently opened label entry with the letter `u` in the buffer. The grid keyloop now dispatches `u` for undo and `Ctrl-R` for redo, tested before the printable fallthrough (order matters here; placing the case after it is a no-op). `Ctrl-Z` / `Ctrl-Y` are retained as aliases, so no existing muscle memory breaks. The code was changed to match the documentation rather than the reverse: the app is vi-styled throughout, `Ctrl-Z` is conventionally SIGTSTP, and the PTY harness's `drain()` helper was written citing "`u` for undo" as its motivating use case (`tests/integration/conftest.py:104`) -- the test it was built for had never been written.

  **Behaviour change:** `u` is no longer available to begin a label. This matches `y`, `p`, `v`, `e`, `E`, `n`, and `N`, which are already consumed the same way; use the `"` label prefix to type a label starting with any of them.

  New `test_undo_redo_via_vi_keys` in the PTY suite, which is the only layer that can reach grid key dispatch (`tui/__init__.py` sits at ~15% line coverage). Verified to fail against the pre-fix binding with the bug visible in the render snapshot as `ENTRY  [PYTHON]\n> u_`.

### Infrastructure

- **A committed `.xlsx` import corpus in `tests/xlsx/`.** Ten small fixture files exercise the OpenXLSX-backed importer across the behaviours it actually has to get right: scalar types (`types.xlsx` -- ints/floats/negatives/scientific, and booleans which import as the text labels `TRUE`/`FALSE`), formulas re-evaluated by gridcalc (`formulas.xlsx`, including a divide-by-zero that must resolve to `#DIV/0!`), multi-sheet workbook order with a cross-sheet formula and a space in a sheet name (`multisheet.xlsx`), sparse layout with cells exactly on and one past the 256-column / 1024-row bound to prove out-of-range cells are dropped rather than crashing (`sparse.xlsx`), the text-vs-number interpretation where numeric-looking strings like `"007"` become numbers while `"123abc"` stays a label (`text_and_numbers.xlsx`), dates importing as their Excel serials (`dates.xlsx`), a unicode sheet name and content -- accents/CJK/Cyrillic/math symbols, no emoji (`unicode.xlsx`), an entirely empty workbook (`empty.xlsx`), defined names across sheets (`named_ranges.xlsx` -- cross-sheet/single-cell/same-sheet names, and a formula-valued name that must be skipped), and a table + embedded chart (`table_and_chart.xlsx` -- the import must not choke on the table/chart parts, the underlying cells load as plain data, a plain-range formula works, and a structured `SalesTable[Amount]` reference is pinned as unsupported).

  Unlike `test_xlsx_io.py`, which builds files with openpyxl in `tmp_path`, `test_xlsx_fixtures.py` loads pre-built files, so the reader is testable with no third-party dependency and the corpus doubles as a persistent regression baseline. `tests/xlsx/generate_fixtures.py` reproduces every file deterministically (no timestamps or random values in the content) and documents what each one holds. 43 tests.

## [0.2.0]

### Added

- **`LET` local bindings in EXCEL/HYBRID formulas.** `LET(name1, value1, [name2, value2, ...], calculation)` binds intermediate results to names, so a subexpression is written (and computed) once and reused: `=LET(x, SUM(A1:A9), x/COUNT(A1:A9))`. Implemented entirely in the AST evaluator (`formula/evaluator.py`), not the flat builtins dict, because the binding form breaks the two assumptions the normal dispatch rests on -- eager call-by-value and a flat, read-only namespace. `Env` grew a lexical scope stack (`push_scope`/`pop_scope`/`lookup_local`); `_eval_name` resolves locals before named ranges; and `_eval_let` binds each `(name, value)` pair into a pushed scope -- later pairs may reference earlier ones -- before evaluating the final calculation, popping the scope in a `finally` so the stack stays balanced even on error. Malformed arity (an even argument count) or a non-name binding target yields `#VALUE!`. No parser change was needed: `LET(x, 5, x+1)` already parsed to a `Call` with a `Name` binding target, and dependency extraction already ignores unknown names. `LAMBDA` remains unimplemented -- it needs a first-class function value type and call-on-expression in the grammar. 10 new tests in `TestLet`.

- **System clipboard integration.** Copy/paste now exchanges data with other programs, not just within gridcalc. New `tui/osclip.py` provides `SystemClipboard`, which shells out to the platform tool (pbcopy / pbpaste on macOS; wl-clipboard, xclip, or xsel on Linux; clip / `Get-Clipboard` on Windows) and degrades to a no-op when none is on `PATH`, so the TUI never crashes on a headless box. Yanking a region additionally pushes a TSV of display *values* to the OS clipboard (the interchange convention); pasting pulls in content copied from another program -- detected as OS-clipboard text differing from what gridcalc last pushed -- and writes it as values, while gridcalc's own copies still round-trip through the full-fidelity internal store with formulas and formatting intact. OS access is injected into `Clipboard`, so `Clipboard()` with no backend stays internal-only and nothing shells out under test. TSV encode/decode and the new `cell_clip_value` display helper (`tui/format.py`) are pure. 12 new tests (`TestTsvSerialization`, `TestSystemClipboard`). The non-macOS backends are written but unverified on real hardware.

- **2D-aware dynamic arrays (`SORT`, `UNIQUE`, `FILTER`).** These previously flattened a 2D range to a single list; `SORT` additionally raised `TypeError` on any mixed-type column. They now operate on whole rows (or columns) and preserve the result shape: `SORT` orders rows by the `sort_index` column (or columns by row when `by_col` is set) with an Excel type-ordered, blanks-last comparator; `UNIQUE` de-duplicates whole rows/columns; `FILTER` selects whole rows or columns depending on whether `include` matches the row or column count (`#VALUE!` when it matches neither). All carry the result `cols` so downstream `INDEX` and further composition stay correct. New `TestArrayFunctions2D`.

- **Excel-style label overflow.** A LABEL cell whose text exceeds the column width now visually spills into adjacent empty cells to the right, matching the long-established spreadsheet convention. Implemented as a second rendering pass (`_paint_label_overflow` in `tui.py`) that runs after each row's standard per-cell render and overpaints only the overflow portion -- chars from offset `cw` onward -- into the empty neighbors. The two-pass split keeps the main loop's cursor / selection / mark / lock / style handling unchanged.

  Spillover stops on the first neighbor that holds content (NUM, LABEL, FORMULA) or carries cursor / selection / mark state, so those cells keep their own visual state. The leading `"` label-prefix is stripped before measuring length, so labels typed as `"foo` are sized by their visible content. Off-by-default would not match user expectations on first launch -- the feature is always-on; cells that fit their own column are unaffected.

- **Goal-seek via `:goal`.** One-dimensional root-find that adjusts a variable cell to make a formula cell evaluate to a target value -- the spreadsheet what-if pattern most often used in practice ("what input makes this output equal X?"). Invocation:

  ```text
  :goal <formula_cell> = <target> by <var_cell> [in <lo>:<hi>]
  ```

  The variable cell must hold a value (not a formula, mirroring the decision-cell rule in `:opt`). When the `in <lo>:<hi>` clause is omitted, `goalseek._auto_bracket` walks geometrically outward from the variable's current value until f changes sign. The search uses plain bisection (`src/gridcalc/goalseek.py`); Brent's method would converge faster but adds edge cases that aren't justified at spreadsheet scale where each iteration is a full `Grid.recalc()` and 30-ish iterations run in milliseconds.

  On success the variable cell holds the solved value and the rest of the sheet recalculates to reflect it; the pre-search snapshot lives on the undo stack so `u` rolls back. Failure paths (non-convergence, no sign change in the bracket, variable doesn't influence target, bad cell selection) restore the variable cell to its original value and pop the undo entry. Unlike `:opt`, goal-seek isn't persisted in the workbook -- it's a one-shot operation whose entire state is the three short args, so retyping is faster than naming. Reference: `examples/example_goal.json` (a 2-cell `=2*A1+3` demo with three try-these one-liners on the sheet).

- **Linear and mixed-integer programming via `:opt`.** New sheet-level optimizer that builds an LP (or MIP) from cells in the active sheet and solves it via a vendored lp_solve 5.5. The user-facing model is sheet-resident: one objective cell containing a linear formula, a list of decision variable cells holding numeric values, and a list of constraint cells containing comparison formulas (e.g. `=A1+A2<=10`). The constraint cells also evaluate normally during recalc, so the sheet shows live feasibility (`TRUE`/`FALSE`) before and after the solve. Models are **workbook-persistent**: the spec the user types is stored in the JSON file under `"models": {<name>: {...}}` and re-runnable across sessions without retyping. The `:opt` dispatcher has six forms:

  ```text
  :opt                                       # run the saved 'default' model
  :opt max|min <cell> vars <cells> st <cells> [bounds <spec>] [int <cells>] [bin <cells>]
                                             # solve inline AND save as 'default'
  :opt def <name> max|min <cell> ...         # save under <name>; does NOT execute
  :opt run [<name>]                          # execute saved model (default: 'default')
  :opt list                                  # show saved model names
  :opt undef <name>                          # remove a saved model
  ```

  The optional `int` and `bin` clauses flag decision variables as integer-valued or binary (0/1) respectively, routing the solve through lp_solve's branch-and-bound. `bin` clamps bounds to `[0, 1]` regardless of the `bounds` clause; a variable in both `int` and `bin` is rejected as a programming error. Clauses can appear in any order after `st`.

  Cell lists accept ranges (`A1:A5`) or comma-separated refs (`A1,A3,B5`); bounds are `A1=lo:hi,B2=lo:hi` with `inf`/`-inf` accepted for unbounded sides. On `OPTIMAL`/`SUBOPTIMAL`, the decision cells are overwritten with the optimal values, `Grid.recalc()` propagates through the rest of the sheet, and the status bar shows `opt: OPTIMAL  obj=<value>`. The pre-solve grid snapshot is recorded via `UndoManager.save_grid` so `u` rolls the optimization back; failure paths (infeasible, unbounded, malformed command) pop the undo entry so it isn't a no-op surprise.

  Saved models live on `Grid.models: dict[str, OptModel]`, parallel to `Grid.names` for named ranges. `OptModel` (in `src/gridcalc/opt.py`) stores the *spec strings* the user typed (`"A4:A5"`, `"D4:D6"`, `"A1=-inf:10"`) rather than pre-resolved cell coordinates, so range and list syntax round-trip through save/load verbatim and parse errors surface at `:opt run` time, not silently at load. Malformed `models` entries in a loaded JSON file are skipped (not raised) so one bad entry can't block opening the rest of the workbook.

  The optimizer is built from four layers. (1) Vendored lp_solve 5.5 in `thirdparty/lp_solve_5.5/` with a hand-written `CMakeLists.txt` that mirrors the canonical source list from `lpsolve55/ccc`, picks the LUSOL inverse engine (`INVERSE_ACTIVE=INVERSE_LUSOL`), and suppresses lp_solve's own warnings (`-w`) so they don't drown the project's. The static archive `lpsolve_static` is `EXCLUDE_FROM_ALL` and only pulled into the wheel via `_opt`. (2) A minimal nanobind bridge `src/gridcalc/_opt.cpp` exposing one entry point `solve_lp(c, A, sense, rhs, lb, ub, maximize=False, integer_vars=[], binary_vars=[]) -> Solution` with dense matrices, plus the `LE`/`GE`/`EQ` and status constants (`OPTIMAL`, `INFEASIBLE`, `UNBOUNDED`, etc.). `set_int` and `set_binary` are applied after the bounds dispatch (binary clamps bounds to [0,1] so order matters); the bridge rejects a column appearing in both sets. Variable bounds dispatch on infinity-ness to four lp_solve calls (`set_bounds` / `set_lowbo` / `set_upbo` / `set_unbounded`) because `set_bounds(lp, j, -1e30, 1e30)` stores literal-1e30 finite bounds rather than treating them as ±inf, which produces feasible-but-huge optima on otherwise unbounded problems. A post-solve guard normalizes lp_solve's degenerate-presolve case (a free variable unreferenced in any constraint reported as `OPTIMAL` with the objective pinned at 1e30) to `UNBOUNDED`. (3) `src/gridcalc/opt.py` is the Python orchestrator. Its core is a linearity walker over gridcalc's formula AST: cell references that resolve to decision variables become coefficients, every other cell is folded into the constant term using its currently evaluated value, and the whitelisted node set (`Number`, `CellRef`, `BinOp` with `+ - * /`, `UnaryOp`, `Percent`, `Call("SUM", RangeRef|expr)`) rejects everything else with `NotLinear`. The walker is the safety boundary for the optimizer -- nodes that could be a sandbox concern (`Name`, `PyCall`, arbitrary `Call`, ranges outside SUM) never reach any eval path. Constraint extraction splits a comparison-rooted formula into LHS/RHS linear forms and rebalances them into `(coeffs, sense, rhs)`; `<>` is rejected explicitly. Cross-sheet references (`Sheet2!A1`) are rejected up-front via `_check_sheet` rather than silently treated as referring to the active sheet, which would produce wrong coefficients. `solve()` orchestrates the whole pipeline, refusing formula cells as decision variables so the operator never silently destroys live computation, and adding back the objective formula's constant term to the reported objective value. The walker parses cell formulas on-demand when `cell.ast` is `None` (which is the default in LEGACY mode, where the engine evaluates via Python `eval` of transformed text rather than through the AST). (4) The TUI integration in `cmd_opt` is a small dispatcher on subcommands (`def`/`run`/`list`/`undef`/inline); shared parsing lives in `_parse_opt_inline` and shared execution in `_execute_model` so the inline-and-store path and the def/run paths cannot drift apart. The inline form (`:opt max ...`) always stores the model under `default` before running, so the very first invocation captures the LP in the workbook -- a `:w` after that persists it and bare `:opt` re-runs it on reopen. Reference: `examples/example_lp.json` (ships with three pre-saved models -- `default`, `with_caps`, `integer_mip` -- so `:open ... :opt` works out of the box and `:opt run integer_mip` demonstrates an integer solution differing from the continuous relaxation).

- **Headless PTY harness for the curses TUI.** New `tests/integration/` directory with a `TuiSession` fixture that spawns the real `gridcalc` binary attached to a `pty.openpty()` pair, drives it via keystroke bytes written to the master fd, and asserts on ANSI-stripped rendered output. This is the only test layer that exercises curses end-to-end -- input handling, rendering, redraw -- which `MockStdscr`-based unit tests cannot reach. The harness is gated behind a `tty` pytest marker and excluded from the default `make test` run via `addopts = "-m 'not tty'"` in `pyproject.toml`; it is invoked explicitly via the new `make test-tty` target. Auto-skips on platforms without `pty` (Windows) and when the built entry point is missing. Smoke tests currently cover the `:opt` command's OPTIMAL path against `example_lp.json`, bare `:opt` re-running a workbook-saved `default` model, the malformed-command and bad-constraint-cell error paths, and the `:goal` command's full flow against `example_goal.json`.

- **User-configurable keybindings.** All five TUI contexts (`grid`, `entry`, `visual`, `cmdline`, `search`) dispatch through a config-driven keymap before falling back to hardcoded defaults. Bindings live in `gridcalc.toml` under `[keys.<context>]`:

  ```toml
  [keys.grid]
  next_sheet = ["Tab", "F4"]
  prev_sheet = ["S-Tab", "F3"]
  cursor_left  = ["Left", "h"]
  cursor_down  = ["Down", "j"]
  cursor_up    = ["Up", "k"]
  cursor_right = ["Right", "l"]
  ```

  No defaults are shipped -- every binding is opt-in, so the hardcoded fallback chain (arrow keys, `Tab`-as-cursor-right, etc.) is unaffected for users who don't write a `[keys]` block. New module `src/gridcalc/keys.py` parses an emacs-short grammar (`Tab`, `S-Tab`, `C-x`, `C-Right`, `F3`, literal chars) and rejects combinations with no portable terminal encoding (`C-Tab`, `M-<anything>`, `C-<punctuation>`, `S-<anything-but-Tab>`) at config load with structured warnings on stderr; resolution to a curses keycode is deferred to `mainloop` entry so terminfo-derived caps like `kRIT5` (`C-Right`) can fail soft on terminals that don't define them. Action vocabulary is curated per context (~25 actions total) and frozen at module load time. `[keys.entry]`, `[keys.cmdline]`, and `[keys.search]` are text-input contexts: printable bytes (`32 <= ch < 127`) bypass the dispatcher and self-insert into the buffer regardless of any binding -- so a stray `[keys.entry] cancel = ["a"]` cannot lock the user out of typing the letter `a`. `Config.keys: dict[str, dict[str, list[ParsedKey]]]` carries the parsed (but unresolved) bindings; `keys.build_resolved_keymap` does the curses-bound resolution and conflict detection. Reference: `docs/keybindings.md`.

- **`Grid.next_sheet()` / `Grid.prev_sheet()`.** Engine helpers that advance / retreat the active sheet with wrap-around at the ends and a no-op on a single-sheet workbook. Used by the `next_sheet` / `prev_sheet` actions in the new keybindings system, but standalone-callable as well.

- **xlsx export now preserves formula text alongside cached values in EXCEL mode.** `Grid.xlsxsave` (engine.py) now emits formula cells with both the formula string and a cached numeric value rather than only the evaluated number. The native writer (`src/gridcalc/_core.cpp`) gained a `kind == "f"` payload that calls `cell.formula() = ...` and (optionally) sets the cached value; the leading `=` is stripped before handing the string to OpenXLSX. Only `Mode.EXCEL` opts in -- gridcalc's LEGACY/HYBRID formula syntax is not guaranteed to be valid Excel, so emitting formula text in those modes risks producing files Excel can't evaluate. The reader path was already capable of preserving formulas; this closes the export-side gap. New `examples/example_multisheet.xlsx` fixture and `test_example_multisheet_xlsx_roundtrip_preserves_formulas` verify a real `.xlsx` file round-trips with formulas intact and a cached value that openpyxl returns under `data_only=True`.

- **Multi-sheet workbook support.** `Grid` now models a workbook of named sheets rather than a single flat cell store. Formulas can reference cells on other sheets (`=Sheet2!A1`, `=SUM(Sheet2!A1:A10)`); the dep graph tracks subscribers across sheets so cross-sheet recalc works. JSON and xlsx I/O round-trip every sheet. Five-phase rollout, all shipped:

  - **Phase 1 — `Sheet` class.** New `Sheet` (`engine.py`) owns `_cells`, `_circular`, and the cursor (`cc`, `cr`). `Grid` gains `sheets: list[Sheet]`, `active: int`, and an `_active` shortcut. `Grid._cells` / `Grid.cells` / `Grid.cc` / `Grid.cr` / `Grid._circular` are now properties that delegate to the active sheet, so all existing single-sheet code keeps working unchanged. Sheet-management API: `add_sheet`, `remove_sheet`, `rename_sheet`, `set_active`, `sheet_names()`. Six obsolete `self.cells = _CellsProxy(self._cells)` rebinds in insert/delete/replicate paths removed (now redundant -- `cells` is a property returning a fresh proxy on each access). 14 new tests in `TestSheetClass`.

  - **Phase 2a — sheet-qualified reference syntax.** Lexer adds `BANG = "!"` token; cellref-shaped tokens followed by `!` now defer to `IDENT` (so `Sheet1!A1` lexes as `IDENT BANG CELLREF`). AST: `CellRef.sheet: str | None` (frozen-dataclass default `None`; equality/hashing preserved). Parser handles `IDENT BANG CELLREF` → sheeted `CellRef`, and `IDENT BANG CELLREF COLON [IDENT BANG] CELLREF` → sheeted `RangeRef`. Cross-sheet ranges (`Sheet1!A1:Sheet2!B5`) are rejected at parse time with `ParseError("cross-sheet ranges are not supported")` -- matches Excel.

  - **Phase 2b — cross-sheet evaluation and recalc.** `Env.get_cell` grows a `sheet` parameter; the engine callback `_cell_lookup_value(c, r, sheet=None)` dispatches via a new `_sheet_cells(sheet)` helper (active sheet when `sheet is None`, looked-up sheet otherwise; unknown sheet returns an empty store so unsheeted-cell semantics apply). `_eval_range` cache key becomes `(sheet, c1, r1, c2, r2)`. The dep graph (`_dep_of`/`_subscribers`/`_volatile`) is now workbook-wide with 3-tuple `(sheet, c, r)` keys; `extract_refs` takes `formula_sheet` and emits fully qualified refs (unsheeted refs inherit the formula's home sheet). `_rebuild_dep_graph`, `_refresh_deps`, `_clear_deps`, `_register_deps`, and `_recalc_topo` updated accordingly. `_recalc_topo` swaps `self.active` per formula during evaluation (then restores) so unsheeted refs in formulas on Sheet2 resolve against Sheet2. Cross-sheet subscriber edges now recalc the dependent formula when the source cell on another sheet changes. 6 new tests in `TestCrossSheet` end-to-end (read, recalc on source change, cross-sheet `SUM` over a range, sheet-keyed subscribers proving same-coord cells on different sheets don't collide).

  - **Phase 3 — TUI sheet UX.** Status bar now shows `<sheet>!<cell>` whenever the workbook has more than one sheet (single-sheet workbooks keep the original ` A1 ` chrome unchanged). New `:sheet` command suite handled in `cmdexec` (`tui.py`):

    - `:sheet` / `:sheet list` -- print all sheets, active marked `*`.

    - `:sheet add NAME` -- append a new sheet (does not switch).

    - `:sheet del NAME` -- remove sheet (refuses the last one).

    - `:sheet rename OLD NEW` -- rename, then rebuild the dep graph (since dep keys carry sheet names).

    - `:sheet NAME` / `:sheet N` -- switch active sheet by name or zero-based index. Known limitation: `:sheet rename` does not yet rewrite formula text that references the old name; that's tracked as a phase 4 follow-up. Keybindings (e.g. PgUp/PgDn for sheet cycling) are deferred until a broader keymap-customisation story exists. 9 new tests in `TestCmdSheet`.

  - **Phase 4 — JSON v2 format.** `FILE_VERSION` bumped to 2. `jsonsave` now writes a per-sheet payload:

    ```json
    {
      "version": 2,
      "mode": "EXCEL",
      "active": "Sheet1",
      "sheets": [
        {"name": "Sheet1", "cells": [...]},
        {"name": "Other",  "cells": [...]}
      ],
      "names": {...}, "code": "...", "libs": [...], "requires": [...]
    }
    ```

    `jsonload` accepts both: a v1 file (no `sheets` key, top-level `cells`) loads into the auto-created Sheet1; a v2 file replaces the auto-created sheet with the saved set, restores the `active` sheet by name (defaults to first sheet when missing or unknown). Cell encoding/decoding extracted to `_encode_sheet_rows` / `_load_cells_into_active` helpers shared by both paths. Cross-sheet recalc survives a save/load cycle. 5 new tests in `TestJsonV2MultiSheet`.

  - **`:sheet rename` now rewrites formula text.** Phase 3 left formulas referencing the old name returning empty; phase 4 adds `_rewrite_sheet_prefix` (engine.py) and wires it into `Grid.rename_sheet`. The rewriter walks every formula on every sheet, replaces `<old>!` prefixes with `<new>!`, and invalidates the cached AST so the next recalc re-parses. Skips matches inside double-quoted string literals (gridcalc's only string syntax) and requires a non-identifier boundary on the left so `=MyOther!A1` is unaffected when renaming `Other`. 5 new tests in `TestRewriteSheetPrefix`.

  - **Phase 5 — xlsx multi-sheet I/O.** `_core.xlsx_read` (C++/OpenXLSX) now iterates every sheet and returns `list[(sheet_name, col, row, text)]` in workbook order; `_core.xlsx_write` accepts `list[(sheet_name, col, row, kind, value)]` and creates worksheets lazily by renaming the default sheet on first use and `addWorksheet`-ing thereafter. Python wrappers `_xlsx_read_cells` / `_xlsx_write_cells` and `Grid.xlsxload` / `Grid.xlsxsave` updated to per-sheet payloads: load groups by sheet preserving workbook order (first xlsx sheet becomes active and replaces the auto-created `Sheet1`); save iterates `g.sheets` and emits each cell with its sheet name. ``.pyi`` stub updated. xlsx still stores evaluated values rather than formulas (formula round-trip is a separate TODO item), but cross-sheet formula *values* survive a save/load cycle. 3 new tests in ``tests/test_xlsx_io.py``: multi-sheet load preserves sheet names + per-sheet cells; multi-sheet save writes every sheet; cross-sheet formula round-trip preserves the evaluated value.

  Multi-sheet rollout complete. Single-sheet workbooks behave identically (1031 tests pass with no behavioural regressions). Remaining xlsx-compat work (formula round-trip, dates, styles) is tracked separately.

  - **`:sheet move NAME N`** reorders a sheet to a zero-based position (`Grid.move_sheet`). Active-sheet identity is preserved -- if the moved sheet is active it follows; if some other sheet is active, its index is recomputed so the same sheet stays active. Dep graph keys carry sheet *names*, so reordering does not invalidate the graph -- no rebuild needed. 7 new engine tests in ``TestSheetClass`` plus 3 TUI tests in ``TestCmdSheet``.

  - **Multi-sheet example**: ``examples/example_multisheet.json`` is a 3-sheet EXCEL-mode budget model (`Inputs`, `Metrics`, `Summary`) that demonstrates cross-sheet formulas (`=Inputs!B2-Inputs!C2`), cross-sheet aggregates (`=SUM(Inputs!B2:B5)`), and `INDEX`/`MATCH` on Metrics columns to pick the best/worst quarter. Loaded by `TestExampleMultiSheet::test_loads_and_computes` as a smoke test for the multi-sheet load path.

- **Typed per-cell errors with `Cell.err` and `Cell.err_msg`.** New `Cell.err: ExcelError | None` and `Cell.err_msg: str | None` slots capture the Excel error code and a human-readable message for any failed formula. `_store_formula_result` records `ExcelError` returns from EXCEL/HYBRID; `_recalc_legacy` maps validation failures to `#NAME?` (with the validator's reason in `err_msg`) and `eval` exceptions to `#VALUE!` (with `TypeName: msg` in `err_msg`). An `ExcelError` returned through LEGACY's `eval()` (e.g. from a `VLOOKUP` returning `#N/A`) is now stored verbatim instead of being flattened to NaN. Errors propagate through `Cell.copy_from` / `snapshot()` so undo/redo preserves them. TUI rendering: `fmtcell` shows the error code (e.g. `#VALUE!`) right-aligned in the cell, and the status bar appends the `err_msg` when the cursor is on an error cell. New `ExcelError.CIRC = "#CIRC!"` distinguishes structural cycles from generic `#VALUE!`; all three cycle-flagging sites (`_recalc_legacy`, EXCEL/HYBRID fixed-point, `_recalc_topo` unresolved-closure path) now set `cl.err = ExcelError.CIRC`. 10 new tests across `TestCodeBlockError`, `TestCellError`, `TestCircularError`.

- **Code-block exec failures surfaced via `Grid.code_error`.** New `Grid.code_error: str | None` captures the exception type and message when a user code block fails to load. Previously `contextlib.suppress(Exception)` silently dropped exec failures in both `_recalc_legacy` (engine.py:948) and `_build_py_registry` (engine.py:1109, HYBRID's `py.*` gateway), leaving the user with NaN cells and no diagnostic. Both sites now `try`/`except`, store the message, and clear it on success / no-code. The TUI status bar appends `[CODE ERR: <msg>]` whenever `g.code_error` is set, so the failure is visible until the user fixes the block. `contextlib` import dropped (no remaining uses).

- **Persistent "SANDBOX OFF" banner in the status row.** When the sandbox is disabled (`GRIDCALC_SANDBOX=0` or `sandbox = false` in config), the top status row renders a red-on-default reverse-bold `SANDBOX OFF` indicator right-aligned over the existing chrome. The user has continuous on-screen evidence that loaded code is running unrestricted; previously there was no indication after the trust prompt closed.

- **Trust-prompt code-block pager.** The `v` viewer in the trust prompt previously truncated to `curses.LINES - 2` with no scrolling, so any block longer than ~50 lines authorised invisible code at the tail. New `_view_code_block` helper paginates with j/k (line), space/b (page), g/G (top/bottom), q (back); footer shows `lines N-M/total` and the keymap.

- **Atomic two-phase undo/redo apply.** `UndoManager._apply` now builds the rollback snapshot in phase 1 (read-only — no stack mutation if it raises), then commits the restore in phase 2 inside a try/except that rolls back from the snapshot on failure and leaves the source entry on the stack so the user can retry. The prior implementation pushed the reverse entry to `to_stack` *before* the mutation loop, so a mid-restore failure could drift both stack and grid. New `test_undo_atomic_on_apply_failure` injects a failing `Cell.copy_from` and verifies stacks/grid stay consistent.

- **Config loader diagnostics.** `Config.warnings: list[str]` collects: TOML parse errors (previously swallowed), unknown top-level keys (typo guard), out-of-range numeric values, and wrong-type entries. New `emit_warnings(cfg)` prints each as `gridcalc: config warning: <msg>` to stderr; called once from `tui.main` after `load_config`. 5 new tests covering parse-error capture, unknown-key warnings, width out-of-range, format validation, and the no-warning happy path.

- **`requires` field accepts version specifiers.** `load_modules` now parses each spec as `name`, `name==1.2.3`, `name>=1.0`, `name<=`, `name>`, `name<`, or `name~=`. Version is checked against `importlib.metadata.version(name)`; mismatches surface as `'name': installed X does not satisfy >=Y` errors. Bare names keep prior behavior. Stdlib modules with no distribution metadata report `metadata not found` when pinned. New `_parse_requirement`, `_version_tuple`, `_check_version` helpers in `sandbox.py`; sites that classified raw `requires` strings (`FileInfo` blocked / side-effect lists) now strip the spec first. 8 new tests across `TestLoadModules` and `TestParseRequirement`.

- **CLI accepts `.xlsx` files directly.** `gridcalc model.xlsx` dispatches to `Grid.xlsxload` (the OpenXLSX-backed C++ path) instead of `jsonload`. Detection is by extension match. Sandbox trust prompt is skipped for xlsx (no code-block surface). Help string updated to ``Usage: gridcalc <sheet.json | sheet.xlsx>``.

- **Per-recalc range materialisation cache.** `Env._range_cache` (evaluator.py) memoises the materialised `Vec` for each ``(c1, r1, c2, r2)`` range encountered during a single recalc pass. `_eval_range` checks the cache before walking cells; subsequent references to the same range reuse the result. Topological recalc evaluates in dep order so source cells finalise before any consumer reads them — cache liveness is bounded by the closure pass and remains sound. The legacy fixed-point `_recalc_formula` clears the cache between iterations because values can change across passes. Hit rate on range-heavy sheets is ~10×; on a 25K-cell range-heavy benchmark this cuts full recalc 871 ms → 259 ms (-70%) and surgical edits 23 ms → 10 ms (-57%).

- **Skip redundant `_rebuild_dep_graph` on cold load.** `jsonload`'s per-cell `_setcell_no_recalc` already populates `_dep_of` / `_subscribers` / `_volatile` via incremental `_refresh_deps` calls. The subsequent `recalc()` previously walked every formula AST a second time to rebuild the same graph from scratch. New `Grid._dep_graph_built` flag tracks whether the graph is consistent; set True at the end of `_rebuild_dep_graph` and at the end of `jsonload` when mode is non-LEGACY. `_recalc_topo` checks the flag and skips the rebuild when the graph is current. Cold load on ranges sheet: 1267 ms → 677 ms (-47%); typical mixed sheet: 662 ms → 476 ms (-28%).

- **`benches/` profiler harness.** New `benches/gen_sheet.py` produces four representative sheet shapes (wide independent formulas, long chains, range-heavy aggregates, realistic mix) at ~30K cells each. `benches/run.py` wraps `cProfile` around four operations (cold load, full recalc, surgical edit, save) per shape and prints top-N hotspots plus a one-page summary. `make bench` runs end-to-end; `make bench-clean` removes fixtures. Used to identify the two optimisations above.

- **2D-aware `Vec` (Phases 1-4 of `docs/2d-vec-design.md`).** Foundation for `TRANSPOSE`/`LINEST`/`HSTACK`/2D `CHISQ.TEST`/spill semantics.

  - **Phase 1 — shape API on `Vec`** (`engine.py`): new `is_2d`, `rows`, `shape`, `at(r, c)` (1-based), `row(i)`, `col(j)`, `iter_rows()`. `__repr__` now shows shape: `Vec[2x3]([...])`. `__iter__`/`__len__`/ `__getitem__` keep flat semantics so existing `SUM`/`AVG`/etc. consumers stay correct. A 1D `Vec` is a column vector (shape `(n, 1)`). 11 new tests in `TestVecShapeAPI`.

  - **Phase 2 — shape preservation through arithmetic + persistence.** `Vec._binop`/`_rbinop`/`__neg__`/`__abs__` and the evaluator's `_vec_apply2`/`_vec_apply1` now forward `cols` whenever inputs share or imply a shape. Mismatched 2D shapes emit per-element `#VALUE!` instead of silently zip-pairing. New `Cell.arr_cols: int | None` slot; `_store_formula_result` stores `result.cols` alongside `arr`, and `_cell_lookup_value` rebuilds `Vec(cl.arr, cols=cl.arr_cols)`. All ~12 `cl.arr = ...` write sites updated to keep `arr_cols` in lockstep. JSON format unchanged (saves cell *text*, not computed arrays — recalc rebuilds shape from formulas on load). Ship gate: `=INDEX(A1:B2 + 1, 2, 2)` now picks the bottom-right of a 2D arithmetic result (was broken: `cols` dropped through `+`). 8 new tests in `TestVecShapePreservation`.

  - **Phase 3 — TRANSPOSE + reshape consumers (12 new functions).** `TRANSPOSE` (1D column → 1×n row, 2D row/col swap, round-trip correct), `CHOOSEROWS`/`CHOOSECOLS` (1-based index lists with negative-from-end, accept `Vec`/list of indices via `_normalize_indices`), `TOROW`/`TOCOL` (flatten with `ignore` flags for blanks/errors and `scan_by_column` order; `TOCOL` returns a 1D column vector), `WRAPROWS`/`WRAPCOLS` (reshape 1D into 2D with target row/col length; pad short final chunks `#N/A` by default), `EXPAND` (pad to target shape; smaller target → `#VALUE!`), `TAKE`/`DROP` (positive from start, negative from end, along rows + cols), `HSTACK`/`VSTACK` (proper row interleaving + concatenation, mismatched dims pad `#N/A` to the widest/tallest). 20 new tests in `TestReshape2D`. Ship gate: `=INDEX(TRANSPOSE(A1:C2), 1, 2) == 4` end-to-end.

  - **Phase 4 — `LINEST` family with multi-regressor support (4 new functions).** Hand-rolled `_solve_linear_system` (Gauss-Jordan with partial pivoting, `1e-15` singularity tolerance) on the normal-equations matrix `X'Xβ = X'y`; `_linest_core` builds the design matrix with optional intercept; `_linest_stats_matrix` builds the 5×p Excel stats matrix (row 1 coefficients in Excel order `m_k…m_1, b`; row 2 standard errors via `sqrt(σ²·diag((X'X)⁻¹))`; rows 3-5 r² / standard error / F / df / SS_reg / SS_resid). `LINEST` (single + multi regressor; `const=FALSE` forces through origin; `stats=TRUE` returns the 5×p matrix), `LOGEST` (`LINEST` on `ln(y)` then exp of coefficients), `TREND` (replaces the prior `TREND_SCALAR`, accepts scalar/1D/2D `new_x`), `GROWTH` (TREND on log-scale). Recovers `y = 1 + 2·x₁ + 3·x₂` synthetic to ~1e-9 over 6 observations. 12 new tests in `TestRegressionFamily`.

- **Heavier stat distributions (Tier 4, batch 2; ~25 new dotted names

  - 17 pre-2010 aliases).** Builds on the regularised incomplete beta (`_incbeta`) infra from batch 1 plus a new regularised lower incomplete gamma (`_gser`/`_gcf`/`_incgamma`, Numerical Recipes). Inverses use 200-step bisection on the CDF (1e-12 in p; ~10 decimal-digit accuracy in x).

  - **F**: `F.DIST`, `F.DIST.RT`, `F.INV`, `F.INV.RT`.

  - **Chi-square**: `CHISQ.DIST`, `CHISQ.DIST.RT`, `CHISQ.INV`, `CHISQ.INV.RT`, `CHISQ.TEST` (1D arrays, `df = n − 1`; 2D contingency form blocked on 2D Vec).

  - **Gamma family**: `GAMMA`, `GAMMALN`, `GAMMALN.PRECISE`, `GAMMA.DIST`, `GAMMA.INV`.

  - **Beta**: `BETA.DIST` (with `[a, b]` bounds), `BETA.INV`.

  - **Lognormal**: `LOGNORM.DIST`, `LOGNORM.INV`.

  - **Weibull**: `WEIBULL.DIST`.

  - **Hypergeometric / negative binomial / inverse binomial**: `HYPGEOM.DIST` (with cumulative), `NEGBINOM.DIST`, `BINOM.INV`.

  - **Hypothesis tests**: `T.TEST` (paired / equal-var / Welch), `Z.TEST` (one-tailed; sample stdev when σ omitted), `CONFIDENCE.T`.

  - **Other**: `STANDARDIZE`, `PHI`, `PROB`.

  - **Pre-2010 aliases**: `FDIST`/`FINV` (right-tail), `CHIDIST`, `CHIINV`, `CHITEST`, `GAMMADIST`, `GAMMAINV`, `BETADIST`, `BETAINV`, `LOGNORMDIST`, `LOGINV`, `WEIBULL`, `HYPGEOMDIST`, `NEGBINOMDIST`, `CRITBINOM`, `TTEST`, `ZTEST`.

  - 19 new tests cross-checked against Excel reference values (≥5–9 sig figs).

- **Mechanical fill-in batch (~32 new functions).**

  - **Math**: `ERF` (one- and two-arg), `ERFC` via `math.erf`/`erfc`.

  - **Tier 4 text parsing**: `TEXTSPLIT` (1D/2D, with `ignore_empty`/ `match_mode`), `TEXTBEFORE`, `TEXTAFTER` (full Excel 365 signatures including negative `instance` from end, list-of-delimiters, `match_end`, `if_not_found`).

  - **Number-base conversion** (12): `DEC2BIN`/`OCT`/`HEX`, `BIN2DEC`/`OCT2DEC`/`HEX2DEC`, plus all six cross conversions. Excel-style 10-digit two's-complement for negatives; per-base range validation; `places` padding with `#NUM!` on overflow.

  - **Scalar forecasting**: `FORECAST`, `FORECAST.LINEAR`, `TREND` (scalar + 1D Vec of new x-values; default `known_x = {1, 2, 3, ...}` when omitted). All reuse `_linreg`. Multi-regressor / array forms blocked on 2D Vec.

  - **D-functions** (12): `DSUM`, `DAVERAGE`, `DCOUNT`, `DCOUNTA`, `DGET`, `DMAX`, `DMIN`, `DPRODUCT`, `DSTDEV`, `DSTDEVP`, `DVAR`, `DVARP`. Shared driver: `_vec_table` decomposes a 2D `Vec` into header + rows, `_resolve_field` accepts column name or 1-based index, `_row_matches_criteria` ANDs across columns within a row and ORs across rows (Excel semantics). 25 new tests.

- **Financial Tier 4 (12 new functions).**

  - **Depreciation**: `SLN`, `SYD`, `DB` (3-decimal rate rounding + month proration), `DDB` (factor-decline, salvage clamp), `VDB` (DDB with optional SL switch; integer periods only — fractional `start`/`end` returns `#NUM!`).

  - **Rate conversion**: `EFFECT`, `NOMINAL`.

  - **Cumulative**: `CUMIPMT`, `CUMPRINC` (sum existing `IPMT`/`PPMT` over a period range).

  - **Date-based & modified IRR**: `XNPV`, `XIRR` (365-day basis, Newton's method); `MIRR` (closed form on negative-flow PV vs positive-flow FV).

  - 14 new tests cross-checked against Excel docs reference values (`SLN(10000,1000,5)=1800`; `DB(1e6,1e5,6,1,7)=186083.33`; `DDB(2400,300,10,1)=480`; `EFFECT(0.0525,4)=0.05354266…`; `MIRR` Excel example = `0.126094`; `XNPV(0.09,…)=2086.65`, `XIRR=0.37336` from Excel docs example).

- **Statistical distributions (Tier 4, batch 1; 13 new dotted names + 10 legacy aliases).** Stdlib-only implementation. Helpers: `_norm_pdf`/`_norm_cdf` via `math.erf`; `_norm_s_inv` via Acklam's rational approximation (max relative error ~1.15e-9); `_betacf` (Lentz CF) and `_incbeta` for the regularised incomplete beta; `_t_cdf` and `_t_inv`/`_t_inv_2tail` (bisection); `_binom_pmf`, `_pois_pmf` via `math.lgamma`. Functions: `NORM.DIST`/`NORM.INV`, `NORM.S.DIST`/`NORM.S.INV`, `T.DIST`/`T.DIST.2T`/`T.DIST.RT`/ `T.INV`/`T.INV.2T`, `BINOM.DIST`, `POISSON.DIST`, `EXPON.DIST`, `CONFIDENCE.NORM`. Pre-2010 aliases: `NORMDIST`, `NORMINV`, `NORMSDIST` (1-arg, always cumulative), `NORMSINV`, `TDIST` (legacy 3-arg right/two-tail), `TINV` (legacy two-tailed), `BINOMDIST`, `POISSON`, `EXPONDIST`, `CONFIDENCE`. 17 new tests cross-checked against Excel reference values to ≥5 sig figs.

- **Excel function library: Tier 1 + Tier 2 (~60 new functions).**

  - **Multi-criteria aggregates**: `SUMIFS`, `COUNTIFS`, `AVERAGEIFS`, `MAXIFS`, `MINIFS`.

  - **Date/time**: `NOW`, `TODAY`, `DATE`, `TIME`, `DATEVALUE`, `TIMEVALUE`, `YEAR`, `MONTH`, `DAY`, `HOUR`, `MINUTE`, `SECOND`, `WEEKDAY`, `EDATE`, `EOMONTH`, `DATEDIF`, `NETWORKDAYS`, `WORKDAY`. Excel epoch (1899-12-30) so serials match Excel's 1900-leap-year convention.

  - **Information**: `ISNUMBER`, `ISTEXT`, `ISBLANK`, `ISERROR`, `ISNA`, `ISERR`, `ISLOGICAL`, `ISEVEN`, `ISODD`, `NA`, `N`.

  - **Text utilities**: `FIND`, `SEARCH`, `REPLACE`, `TEXTJOIN`, `CHAR`, `CODE`, `VALUE`, `TEXT` (subset of Excel format strings).

  - **Statistical**: `STDEV`, `STDEVP`, `VAR`, `VARP`, `CORREL`, `COVAR`, `RANK`, `PERCENTILE`, `QUARTILE`, `MODE`, `GEOMEAN`, `HARMEAN`.

  - **Financial**: `PV`, `FV`, `PMT`, `NPER`, `RATE`, `NPV`, `IRR`, `IPMT`, `PPMT`. `RATE` and `IRR` use Newton's method.

  - **Math**: `CEILING`, `FLOOR`, `MROUND`, `ODD`, `EVEN`, `FACT`, `GCD`, `LCM`, `TRUNC`.

  - **Logical**: `IFS`, `SWITCH`, `IFNA`, `XOR`.

  - **Reference subset**: `CHOOSE`. (`ADDRESS`, `OFFSET` deferred -- `OFFSET` needs dynamic-ref handling.)

  - 39 new tests in `tests/test_libs.py` exercising these via direct calls and end-to-end formula evaluation.

- **`ROW`, `COLUMN`, `ROWS`, `COLUMNS`** via a new raw-args path in the evaluator. Functions registered in `RAW_ARG_FUNCS` (`evaluator.py`) receive AST nodes (`CellRef`, `RangeRef`) plus `Env`, instead of evaluated values. `Env.current_cell` is populated by recalc loops before each formula eval so `ROW()`/`COLUMN()` can report the calling cell. `formula.deps.extract_refs` and `engine._ast_uses_cell` both treat these functions as address-only, so e.g. `=ROWS(A1:B10)` written into a cell inside the range does not register a spurious self-cycle. 8 new tests in `TestRowColumnFunctions`. Total function count: ~108.

- **Topological recalc graph stays consistent across structural edits.** `Grid._rebuild_dep_graph()` walks all formula cells and reconstructs `_dep_of`/`_subscribers`/`_volatile`; called from `insertrow`, `insertcol`, `deleterow`, `deletecol`, `swaprow`, `swapcol`, and at the top of `_recalc_topo` on full-recalc paths (handles LEGACY -> EXCEL/HYBRID mode switches and initial loads). `replicatecell` was refactored to route through `_setcell_no_recalc` so the destination cell's deps are tracked. New `TestTopoGraphInvariants` (7 tests) exercises each path with a forward/reverse-index consistency check.

- **`jsonload` uses bulk-set semantics**: was N x O(formulas) per-cell recalcs; now single recalc at the end. 5000-cell load: ~18 ms.

- **LEGACY mode skips dep-graph maintenance.** `_refresh_deps` returns early in LEGACY mode -- the graph is unused there (fixed-point recalc). Removes the parsing overhead per cell-write in LEGACY.

- **Topological recalc** (default ON): replaces the fixed-point recalc loop with a dependency-graph traversal. `Grid` now maintains forward (`_dep_of`) and reverse (`_subscribers`) indexes built from each formula's AST via `formula.deps.extract_refs`. `recalc(dirty)` computes the transitive closure of changed cells through the reverse index, topologically sorts via Kahn's algorithm, and evaluates each cell exactly once. Cells containing `INDIRECT`/`OFFSET`/`INDEX`/`PyCall` are flagged volatile and unconditionally added to the closure. Surgical edit benchmark (1 source change in a 10,000-cell sheet, 5000 formulas): 7.4 ms -> <0.1 ms. Cycle detection is now structural (Kahn's leftover) rather than "didn't converge in 100 iterations". Design rationale and remaining phases in `docs/topological.md`. The legacy fixed-point path (`Grid._recalc_formula`) remains in the codebase one release as a fallback, gated by `_use_topo_recalc = False` per-instance or `GRIDCALC_TOPO=0` for the test suite.

- **`docs/topological.md`**: design note covering the algorithmic motivation, current cost model, the static dep extractor, hard parts (dynamic refs, range explosion, named ranges, py.* gateway, graph mutation, LEGACY mode), the phased implementation plan, open questions, and triggers for when to revisit.

- **Native xlsx I/O via OpenXLSX** (nanobind `_core` extension): xlsx read and write now go through a C++ binding around vendored [OpenXLSX](https://github.com/troldal/OpenXLSX). On a 5000-cell grid, `_core.xlsx_read` parses in ~4 ms vs. ~80 ms for the prior Python loop. `xlsx_read` iterates `wks.rows() -> row.cells()`, skipping cells that are both empty and formula-free.

- **Build system migration to scikit-build-core + nanobind**: `pyproject.toml` uses `scikit-build-core` as the build backend; CMake builds the `_core` extension and links the OpenXLSX subdirectory under `thirdparty/OpenXLSX/`. `CMAKE_POLICY_VERSION_MINIMUM=3.5` is set so the fetched `miniz` dependency configures under CMake 4.

- **`Grid.setcells_bulk(cells)`**: bulk-set API that defers `recalc()` until all cells are written. Loading 5000 cells via `setcells_bulk` is ~810x faster (5 ms vs 4070 ms) than calling `setcell` N times. `xlsxload` now uses it; combined with the C++ read path, end-to-end load is ~72x faster (12 ms vs 839 ms for 5000 cells).

- **`src/gridcalc/_core.pyi`**: type stubs for the nanobind extension so mypy resolves `_core.xlsx_read` / `_core.xlsx_write`.

### Infrastructure

- **Cross-platform wheel builds and CI fixed end-to-end.** Every target now builds and tests green across `ci.yml`, `build-publish.yml`, and `build-abi3.yml`: manylinux x86_64 + aarch64, macOS x86_64 + arm64, and Windows AMD64. Each failure was platform-specific and had been masked by the one before it:

  - **Linux link failure.** `CMAKE_POSITION_INDEPENDENT_CODE ON` in `CMakeLists.txt`. The static dependencies OpenXLSX fetches (miniz, pugixml) were compiled without `-fPIC`, so GNU ld refused to link `libminiz.a` into the shared `_core` module (`relocation R_X86_64_PC32 ... recompile with -fPIC`). macOS links non-PIC static objects fine, so the break was Linux-only.

  - **Windows compile failure.** `lp_lib.h` defines `isnan` as a macro (`-> _isnan`) on MSVC, turning `_opt.cpp`'s `std::isnan(...)` into `std::_isnan(...)` (`error C2039`). `_opt.cpp` now `#undef`s the macro after the lp_solve include; lp_solve's own sources compile separately and keep theirs.

  - **Windows runtime.** `windows-curses` added as a `sys_platform == 'win32'` dependency -- curses is not in the Windows stdlib and the console entry point is the curses TUI, so the shipped Windows wheel previously crashed on launch.

  - **macOS build failure.** `MACOSX_DEPLOYMENT_TARGET=10.15` on the macOS wheel jobs. cibuildwheel defaults the x86_64 wheel to 10.9, which lacks both nanobind's C++17 aligned `new`/`delete` (10.13+) and OpenXLSX's `std::filesystem` (10.15+). Local builds never hit this because they target the host SDK, not 10.9.

  - **aarch64 timeout.** Linux wheels split into an x86_64 job on `ubuntu-latest` and an aarch64 job on the native `ubuntu-24.04-arm` runner. Building aarch64 under QEMU emulation compiled OpenXLSX so slowly that the job hit the 6h limit and was auto-cancelled.

  - **CI QA job.** mypy now checks `src/gridcalc/` only (it had been checking `tests/` under `strict = true`, emitting 1746 errors); the build matrix moved 3.9 -> 3.10 to match `requires-python`; and `pytest-cov` joined the dev group so the `--cov` test step runs.

  - **Test portability.** `tests/test_tui.py` resolves its example fixture relative to `__file__` instead of the process CWD, so the suite passes under cibuildwheel, which runs pytest from a temporary directory where the old relative path silently missed and left the grid empty.

- **Stable-ABI (cp312-abi3) wheel build path.** A new `.github/workflows/build-abi3.yml` produces a single `cp312-abi3-<platform>` wheel per OS / arch that installs unchanged on every Python >= 3.12. Driven by an opt-in CMake flag (`GRIDCALC_STABLE_ABI=ON`) plus scikit-build-core's `wheel.py-api=cp312`; both passed via `CIBW_CONFIG_SETTINGS`. The CMake side now also requests the optional `Development.SABIModule` component so nanobind's STABLE_ABI mode actually engages (otherwise nanobind silently downgrades it). Local equivalents in the Makefile: `make wheel-abi3` (build the abi3 wheel), `make build-abi3` (in-place dev install with STABLE_ABI on), `make dist-abi3` (abi3 wheel + sdist + twine check). The default `make wheel` / `make build` paths keep emitting per-version artifacts unchanged.

- **`build-publish.yml` corrections.** Pinned all three OS jobs to `pypa/cibuildwheel@v3.4.1` (was a mix of v3.3.1 and v2.23). Dropped `cp39-*` from `CIBW_BUILD` (mismatched `pyproject.toml:requires-python = ">=3.10"`). Fixed a `cp313-*-*` pattern typo. Added `CIBW_ENVIRONMENT: GRIDCALC_SANDBOX=1` so the test command runs with the same sandbox state the local Makefile uses.

### Changed

- **Renamed `LEGACY` mode to `PYTHON`.** The mode is the Python-eval flavor (full expressions, code-block functions reachable without the `py.` prefix, ndarray / DataFrame / list-comprehension support); "LEGACY" implied deprecation, which was never the intent. Changes:

  - `Mode.LEGACY` → `Mode.PYTHON` (integer value unchanged at 3, so `"mode": 3` in JSON keeps working without translation).

  - JSON files containing `"mode": "LEGACY"` continue to load -- `Mode.parse` accepts both `"legacy"` and `"python"` (case- insensitive). New saves always write `"PYTHON"`.

  - `:mode legacy` continues to work; `:mode python` is the canonical form. The invalid-input error message lists `python`.

  - Status bar now shows `[PYTHON]` instead of `[LEGACY]`.

  - Internal renames: `Grid._recalc_legacy` -> `Grid._recalc_python`; docstring and comment references updated across `engine.py`, `opt.py`, `libs/xlsx.py`.

  - Example files `example_lp.json` and `example_goal.json` rewritten to use the new canonical name.

- **`__builtins__` in the LEGACY eval namespace is now read-only.** `_make_eval_globals` wraps the inner allowlisted-builtins dict with `types.MappingProxyType` so a sandbox escape that obtains a reference to `__builtins__` cannot inject `eval`/`__import__`/etc. to poison subsequent formulas in the same recalc. The outer `_eval_globals` stays mutable (lib loading, per-iteration cell-value injection), and the HYBRID `_build_py_registry` shallow copy still works because the proxy points at the same underlying dict, which exec cannot mutate via the proxy. 4 new tests in `TestBuiltinsFrozen` (proxy type, write rejection, name resolution through the proxy, outer-globals mutability).

- **`refabs` returns a named `RefMatch` tuple.** Promoted the unnamed 5-tuple `(chars_consumed, col, row, abs_col, abs_row)` to a `NamedTuple` so call sites self-document. Existing tuple-unpacking call sites (`n, rc, rr, ac, ar = result`) continue to work unchanged.

- **Zero third-party runtime dependencies for the core install.** `numpy`, `pandas`, and `pygments` moved out of `[project.dependencies]` into `[project.optional-dependencies]` as the `[numpy]`, `[pandas]` (implies numpy), `[viz]`, and `[all]` extras. All 300+ Excel functions — including the full statistical-distribution suite, financial functions, the regression family, and the 2D-Vec reshape consumers — work on stdlib alone. `tomli` is the only remaining runtime dep, conditional on Python <3.11. Existing duck-typing helpers (`_is_ndarray`/`_is_dataframe`/ `_is_series`) continue to gate ndarray/DataFrame-aware paths without importing the relevant module.

  - **Optional numpy speedup in regression**: `_solve_linear_system` now tries `numpy.linalg.solve` first (LAPACK-backed; ~100× faster on large systems and more accurate on ill-conditioned designs) and falls back to the existing pure-Python Gauss-Jordan elimination when numpy isn't installed. `_linest_core`'s `X'X` build similarly upgrades to `X.T @ X` when numpy is available.

  - **Pygments fallback**: the trust-prompt code preview (`tui._highlight_code`) falls back to plain (uncoloured) text when Pygments isn't installed.

  - **Tests**: numpy/pandas-dependent classes are now guarded with `@pytest.mark.skipif(not _HAS_NUMPY/PANDAS, ...)`. New `make test-stdlib` target runs the suite in a `uv --isolated` environment with no extras, exercising the optional-import paths. 897 / 46 split (passing / skipped) without extras; full 951 passing with `[all]`.

- **`openpyxl` is now a dev-only dependency**: moved from `[project.dependencies]` to `[dependency-groups].dev`. Runtime xlsx I/O goes through the OpenXLSX-backed `_core`; failures surface as return code -1 (no silent fallback). `openpyxl` is retained in tests as an independent oracle for fixture construction.

- **`engine.setcell` refactored**: per-cell parsing/typing extracted to `_setcell_no_recalc`; `setcell` composes that helper with `recalc()`.

- **`tui.py` split into a `tui/` package.** The 3364-line single-file TUI was the largest module in the tree and mixed every concern -- cell formatting, undo/clipboard, curses rendering, the full `:`-command set, the opt/goal CLI parsing, and the interactive input modes plus the event loop. It is now a package organized by concern, behavior-preserving and verified against the unchanged suite (1219 passing; the 6 PTY integration tests exercise the real curses render path):

  - `format.py` (cell display formatting), `undo.py` (`UndoManager` / `Clipboard`), `render.py` (`draw`, colors, label overflow), `widgets.py` (generic curses input/output helpers), `search.py` (grid search), `objedit.py` (the Vec/ndarray/DataFrame sub-editor), `solve.py` (`:opt` / `:goal`), `commands.py` (all `cmd_*`, `cmdexec`, the interactive cursor commands), and `_state.py` (shared `_cfg`).

  - The public import surface is unchanged: `tui/__init__.py` re-exports every previously module-level name, so `from gridcalc.tui import ...` keeps working.

  - The interactive controller -- `cmdline`, `entry`, `visual_mode`, `mainloop`, the keymap state `_resolved_keymap`, and `_action_for` -- stays in `tui/__init__.py` by design rather than moving to a submodule. The test-suite patches `gridcalc.tui.draw` and rebinds `gridcalc.tui._resolved_keymap` then drives `cmdline`; Python resolves a function's free variables in its *defining* module, so the patched names and their tested callers must share the package namespace for the patches to be observed.

  - Note for the editable install: scikit-build-core pins a module->file map in `_gridcalc_editable.py`, which still pointed `gridcalc.tui` at the old `tui.py`. `make build` (`uv sync --reinstall-package gridcalc`) regenerates it; a rebuild is required after pulling this change.

- **Deduplicated repeated TUI patterns** (alongside the package split, behavior-preserving):

  - `widgets._flash` -- the no-wait bottom-line status message (vs the wait-for-key `show_error`), replacing ~5 inline copies in `solve.py`.

  - `widgets._line_input` -- one single-line edit loop now backs `prompt_filename`, `cmd_width`, `cmd_name`, `cmd_unname`, and the object-editor's mini-input; callers pass an `accept(ch, buf)` predicate to keep their per-field rules (digits-only, identifier rules, ...).

  - `commands._io_command` -- unifies `:csv`, `:xlsx`, and `:pd`, which differed only in default save extension, whether a load clears the grid first, and whether a load marks it dirty.

  - `commands._arrow_move` -- the identical clamped arrow-key cursor move shared by `selectrange` and `replcmd`.

  - `render._fmt_collection` -- the DataFrame / ndarray / Vec status-bar rendering shared by `draw`'s NUM and FORMULA branches.

  - `widgets._line_input` generalized to also back the keybinding-aware prompts. It grew optional hooks -- a `dispatch(ch)` callback (the `_action_for` keymap lookup), a `transform` for typed chars, extra `commit_keys`, and `maxlen` -- so `cmdline()`, `search_prompt()`, `nav()` (live cell-ref validation, Tab-commits, upper-casing), and the `_resolve_fmt()` Python-spec sub-loop now share the one edit loop. The `selectrange()`/`replcmd()` arrow-pick loops are deliberately left standalone: they interleave grid navigation with text entry and aren't a line reader (only the clamped move is shared, as `_arrow_move`).

### Fixed

- **Excel lookup and criteria audit.** A systematic pass over `libs/xlsx.py` against Excel semantics fixed several divergences:

  - `SUMIF`/`COUNTIF` with the not-blank criterion `"<>"` counted blank (`None`) cells as non-blank. `"<>"` is now the exact complement of the blank predicate, and `"="` (like `""`) matches blanks -- so a blank cell is consistently either blank or non-blank across the pair.

  - `AVERAGEIF` with no matching numeric values returned `0.0`; Excel returns `#DIV/0!` (division by a zero count), which already matched `AVERAGEIFS`.

  - `MATCH` returned `#VALUE!` for an out-of-domain `match_type` such as `2` or `-2`; Excel is lenient and clamps by sign (any positive behaves as `1`, any negative as `-1`). Documented `1/0/-1` usage is unchanged.

  - `INDEX(rng, 0, 0)` returned `#REF!`/`#VALUE!`; Excel returns the whole reference. It now returns the entire range as a `Vec` (preserving `cols`), consistent with the existing whole-row / whole- column behaviour for a single zero index.

  - `XLOOKUP` with a 2D `return_array` returned an arbitrary scalar; it now returns the whole matching row as a `Vec`, matching Excel's multi-column spill. A 1D `return_array` still returns a scalar.

  Verified-correct-and-locked with tests (no change needed): `MATCH` `0`/`1`/`-1`, `VLOOKUP`/`HLOOKUP` approximate match, `XLOOKUP`/`XMATCH` next-smaller/next-larger, and bool-vs-number / case-insensitive criteria. Left intentionally (each needs a missing primitive or is genuinely ambiguous in Excel): numeric-vs-text criteria coercion (`COUNTIF({1,2,"3"}, 3)`), date-string criteria, and `SUMIF` with a `sum_range` shorter than the criteria range. New tests across `TestCriteriaAuditFixes`, `TestLookupAuditFixes`, and `TestConditionalAggregates`.

- **Text and booleans now survive range materialization.** `formula/evaluator.py:_eval_range` previously called `_to_number_or_zero` on every cell, flattening text and bools to `0.0`. This silently broke `MATCH("be*", A1:A3, 0)` and similar over real Grid ranges (the lookup column arrived as `[0.0, 0.0, 0.0]`). `_eval_range` now preserves type per cell: numeric -> float, bool -> bool, str -> str, None -> 0.0, ExcelError -> propagate. `Vec.data` widened to `list[Any]`. `Vec` arithmetic (`__add__`/`__sub__`/..., `__neg__`/`__abs__`) goes through new `_vec_elem_op`/`_unary_or_error` helpers that emit per-element `#VALUE!` for non-numeric pairs and propagate `ExcelError`. `SUM`/`AVG`/`MIN`/`MAX` skip strings and bools-from-ranges (Excel's non-`A` aggregate rule); `COUNT` counts numerics only; `ABS`/`SQRT`/`INT` propagate per-element `#VALUE!` for non-numerics. `libs/xlsx.py` audited: `_vec_data` filters numerics; new `_pair_numeric` for paired stats; `CORREL`/`COVAR`/ `_linreg`/`RSQ`/`STEYX`/`_covariance`/`_paired_data`/`RANK`/ `PERCENTILE`/`PERCENTILE_EXC`/`RANK_AVG`/`PERCENTRANK`/`NPV`/`IRR`/ `SUMIF`/`AVERAGEIF`/`_multi_criteria`/`GCD`/`LCM`/`SUMPRODUCT`/ `AVERAGE`/`MEDIAN`/`LARGE`/`SMALL` all skip non-numerics. 10 new tests in `TestRangeTextBool`.

- **`IPMT` sign convention.** Returned positive when paying interest on a positive `pv` (a loan); Excel convention is negative. Fix: `interest = fv_at * rate` (was `-fv_at * rate`); when `when=1` and `period > 1`, discount by one period. `PPMT` and the new `CUMIPMT`/`CUMPRINC` inherit the fix. No existing tests broke (there were no IPMT/PPMT tests before).

### Removed

- **`openpyxl` from sandbox allowlist** (`SIDE_EFFECT_MODULES`): now that it is no longer a runtime dependency, user formulas can no longer `import openpyxl`.

- **Internal `_xlsx_cell_to_text` helper**: no longer needed once the openpyxl read path was removed.

- **Vendored OpenXLSX trimmed** (2.8M -> 1.5M): dropped `Benchmarks/`, `Documentation/`, `Examples/`, `Tests/`, `gnu-make-crutch/`, `Notes/`, `Scripts/`, `Makefile.GNU`, `vcpkg.json`, and `README.md` from `thirdparty/OpenXLSX/`. Retained `CMakeLists.txt`, `cmake/`, `OpenXLSX/`, and `LICENSE.md` (BSD-3 attribution).

- **Legacy fixed-point recalc path** (`Grid._recalc_formula`). Topological recalc (`_recalc_topo`) has been the default for EXCEL/HYBRID modes; the old fixed-point loop -- iterate the whole sheet up to 100 times until values stabilize -- was retained one release as a fallback behind the `_use_topo_recalc` flag and the `GRIDCALC_TOPO=0` env override. With the soak period elapsed, the fallback is gone: `recalc()` dispatches straight to `_recalc_topo` (non-PYTHON modes) or `_recalc_python`, and the `_use_topo_recalc` flag, the now-orphaned `_ast_uses_cell` AST helper (the fixed-point path's direct self-reference detector; topo uses the dep graph), and the `tests/conftest.py` env hook were all removed. Behavior is unchanged -- the topo path was already exercised by the full suite.

## [0.1.3]

### Added

- **Three formula modes** (`EXCEL`, `HYBRID`, `LEGACY`): Each spreadsheet now carries an explicit mode controlling how formulas are evaluated. `EXCEL` uses a strict Excel-compatible grammar (no `eval()`, no Python). `HYBRID` layers a `py.<name>(...)` gateway on top of the Excel grammar so functions defined in the code block remain reachable while keeping the Python boundary visible in every formula that crosses it. `LEGACY` preserves the original Python-eval path with full numpy/pandas/list-comprehension support. Mode is persisted in the JSON file as `"mode": "EXCEL"|"HYBRID"| "LEGACY"`; files without the field load as `LEGACY` for back-compat.

- **Excel formula evaluator** (`gridcalc.formula` package): New lexer, recursive-descent parser, and tree-walking evaluator implementing Excel-style grammar -- operators (`^` right-assoc, `&` concat, `<>`, `<=`, `>=`, `%` postfix), error literals (`#DIV/0!`, `#N/A`, `#NAME?`, `#REF!`, `#VALUE!`, `#NUM!`, `#NULL!`), error propagation through arithmetic, range broadcasting, named ranges, and the `py.*` gateway in `HYBRID`. Replaces `eval()` for `EXCEL` and `HYBRID` cells; `LEGACY` cells still use `eval()`.

- **AST cache on `Cell`**: Parsed-formula ASTs are cached per cell and invalidated on text change, eliminating per-iteration re-parsing in the recalc loop.

- **xlsx interop** (`:xlsx save [file]`, `:xlsx load [file]`): Read and write `.xlsx` files via openpyxl. `:xlsx load` translates Excel formulas into the gridcalc EXCEL grammar, switches the grid to `EXCEL` mode, and auto-loads the Excel function library. `:xlsx save` writes computed values to a single worksheet. Sheet-qualified refs (`Sheet1!A1`), `INDIRECT`, and multi-sheet workbooks are not supported.

- **`:mode [excel|hybrid|legacy]`**: Show or set the current mode. Switching validates every formula with the target evaluator first and refuses the change with a one-line error pointing at the first offender if anything fails. `EXCEL` also rejects switches that would leave a code block in place.

- **Auto-loaded Excel function library**: When mode is `EXCEL` or `HYBRID`, the `xlsx` library (`IF`, `IFERROR`, `AND`, `OR`, `NOT`, `ROUND`, `AVERAGE`, `MEDIAN`, `SUMIF`, `COUNTIF`, `AVERAGEIF`, `VLOOKUP`, `HLOOKUP`, `INDEX`, `MATCH`, `LEFT`, `RIGHT`, `MID`, `LEN`, `TRIM`, `UPPER`, `LOWER`, `SUBSTITUTE`, etc.) is loaded automatically. Previously the library required a manual `g.load_lib("xlsx")`.

- **Mode tag in TUI status bar**: The current mode is shown in the top-right region (`[EXCEL]`, `[HYBRID]`, `[LEGACY]`) using the mode-color attribute.

- **New TUI files default to `HYBRID`**: A fresh TUI session (no file argument) creates a grid in `HYBRID` mode with the xlsx library pre-loaded. Loaded files keep whatever mode their JSON specifies. The library default `Grid()` constructor stays `LEGACY` for back-compat with programmatic users.

- **Example files**: `example_excel.json` (quarterly sales report demonstrating `IF`, `SUM`/`AVG`/`MAX`/`MIN`, `MATCH`, `IFERROR`, named ranges, and range arithmetic) and `example_hybrid.json` (progressive tax calculator using a Python `py.progressive_tax()` alongside Excel formulas for aggregation, plus compound-interest and loan-payment demos).

- **Visual mode delete** (`d` / `Backspace`): In visual selection mode, press `d` or `Backspace` to clear all cells in the selection. Each cell is saved to undo before clearing. A count message is shown in the status bar.

- **Cell edit mode** (`e` / `F2`): Press `e` or `F2` on a non-empty cell to enter edit mode with the existing cell content pre-loaded in the input buffer. Modify the text and press Enter to save, or Escape to cancel. Previously, entering data always started from scratch.

- **Object editor** (`E`): Press `E` on a cell containing a Vec, NumPy array, or DataFrame to open an interactive sub-grid editor. Navigate with arrow keys, edit individual elements with Enter, add/remove rows and columns, and edit DataFrame column headers. `w` saves and exits, `Esc` discards changes. Writes back a literal formula (`=Vec([...])`, `=np.array([...])`, or `=pd.DataFrame({...})`). Supports viewport scrolling for large objects.

- 10 new tests for `_fmt_val` and `_build_formula` covering Vec, ndarray, and DataFrame formula generation with roundtrip verification.

- 162 new tests covering the formula package (lexer, parser, evaluator), mode persistence and dispatch, AST cache, `py.*` gateway, validate-on- mode-change, auto-loaded library, and xlsx round-trip I/O. Total test count: 676 (was 514).

### Changed

- **`openpyxl>=3.1`** added as a runtime dependency for the new xlsx I/O.

- **`Cell.__slots__`** gained `ast` and `ast_text` for the per-cell parsed- formula cache.

- **`Grid.recalc()`** now dispatches by mode: `EXCEL`/`HYBRID` cells go through the new tree-walking evaluator; `LEGACY` cells continue to use `eval()`. Self-reference detection in the new path is structural (AST walk) rather than regex.

- **`IFERROR`** now recognizes the new `ExcelError` enum in addition to `NaN`/`inf`. Previously, errors short-circuited before reaching the function so the fallback was never taken; the evaluator now exempts error-aware functions (`IFERROR`, `IFNA`, `ISERROR`, `ISERR`, `ISNA`) from automatic error propagation on their arguments.

### Fixed

- **String-returning formulas no longer display as `nan`.** Added `Cell.sval: str | None` slot, populated by `_store_formula_result` when a formula returns a string or bool. The TUI render path (`fmtcell`, status bar) prefers `sval` over `val` for FORMULA cells. Bool results also write `val=1/0` so aggregate functions still see a number. `IF(A1>0, "yes", "no")`, `="x" & "y"`, and `=1=1` all render correctly now.

- **`tui.py:1906`** pre-existing `assert headers is not None` replaced with an explicit None guard. Resolves the lone `S101` lint finding the repo had been carrying.

### Verified (no fix needed)

- **`_fixrefs` row/column swap semantics.** REVIEW.md flagged a suspected double-correction; tests in `test_swap_refs.py` confirm the unconditional rewrite is exactly how value-preservation works through `swaprow`/ `swapcol`. Every formula computes the same value before and after a swap, including outside-swap formulas and absolute references.

- **Search direction coordinate ordering.** REVIEW.md flagged a suspected `(r, c)` vs `(col, row)` mismatch; tests in `test_search_direction.py` show both sides of the comparison are `(row, col)` and forward/backward search across same-row and cross-row matches behaves correctly.

- **Backwards-range auto-swap (`B1:A1` -> `A1:B1`).** Matches Excel. Comments added at both swap sites (`_expand_ranges` for LEGACY, `_eval_range` for EXCEL/HYBRID) marking the normalisation as intentional.

## [0.1.2]

### Added

- **Pandas DataFrame support in formulas**: Formulas that return pandas DataFrames or Series are stored on `Cell.matrix`. DataFrames display as `df[3x2]` in the grid, with column names shown in the status bar. Series results are automatically converted to DataFrames via `.to_frame()`. DataFrame equality uses `.equals()` for recalc convergence. Cells holding DataFrames with non-numeric first elements no longer display as ERROR.

- **`:view` command**: View the DataFrame or ndarray in the current cell as a scrollable table with column headers, row numbers, and keyboard navigation (arrows, PgUp/PgDn, Home/End). Works for both DataFrames and NumPy matrices.

- **`:pd load`/`:pd save` commands**: Import and export grid data using pandas. Auto-detects file format from extension: CSV, TSV, Excel (.xlsx/.xls), JSON, and Parquet. `:pd load` places column headers in row 1 and data below. `:pd save` uses row 1 as column headers. Full undo support on load.

- **CSV import/export** (`:csv save [file]`, `:csv load [file]`): Plain CSV export writes evaluated cell values (not formulas). Import parses numbers as NUM cells and text as LABELs. Full undo support on load.

- **Search** (`/`, `n`, `N`): Press `/` to enter a search pattern (case-insensitive substring match against cell text and evaluated numeric values). `n` jumps to the next match, `N` to the previous, both wrapping around. The status bar shows a `[3/12]` position indicator when the cursor is on a match.

- **Cell copy/paste** (`y`/`p`): `y` yanks the current cell (or visual selection) to an internal clipboard. `p` pastes at the cursor. Paste copies cell text verbatim (no reference adjustment, unlike `:r`), preserving styles (bold, underline, format). Full undo support.

- **`:sort` command**: Sort rows by a column. `:sort B` sorts all data rows by column B ascending. `:sort B desc` for descending. Numbers sort before labels; labels sort alphabetically; empties sort last. In visual mode, only the selected rows are sorted (useful for preserving headers). Full undo support.

- **Extended visual selection operations**: `:b` blanks all cells in the selection. `:dr` deletes all selected rows. `:dc` deletes all selected columns. `y` yanks the selection, `p` pastes at the selection origin. All operations support undo.

- **NumPy ndarray support in formulas**: Formulas that return numpy arrays (1-D or N-D) are stored in a new `Cell.matrix` field. Built-in spreadsheet functions (SUM, AVG, MIN, MAX, COUNT, ABS, SQRT, INT) now accept ndarrays in addition to `Vec` and scalar inputs. Matrix cells display a shape summary (e.g. `[3x3]`, `[5]`) in the grid and show element previews in the status bar. Matrix multiplication (`@`), `np.linalg.inv`, `np.linalg.det`, and other numpy operations work across cell references. 0-D arrays are transparently collapsed to scalars. Deep copy on `Cell.copy_from()` and proper cleanup on `setcell()` / `clear()` prevent stale matrix state. Convergence detection in `recalc()` correctly compares ndarrays to avoid false circular-reference marks.

- **Code block validation** (`sandbox.validate_code()`): AST-based security validation for code blocks (multi-statement `exec` mode), applying the same checks as formula validation (dunder access, dangerous names/attributes) plus import blocking for disallowed modules.

- **Syntax-highlighted code preview on load**: The startup trust prompt now displays the file's code block with Pygments syntax highlighting before asking the user to approve. The prompt options were simplified to `[l]oad code`, `[s]kip code`, `[q]uit`.

- 77 new tests: DataFrame formula evaluation (creation, column access, describe, filtering, groupby, Series conversion, recalc stability), pandas load/save (CSV, TSV, JSON, round-trip, no-header mode, error handling), DataFrame display formatting, CSV import/export (basic, empty grid, NaN, labels/numbers, round-trip, error paths), search (labels, numbers, formula values, case-insensitive, next/prev/wrap), search indicator, clipboard (yank/paste single/range, style preservation, formula verbatim copy, undo, empty noop), sort (by column, descending, labels, mixed types, visual selection, undo, invalid column), visual selection blank/delete (range blank, partial, row/col delete, undo), `:pd` and `:csv` command dispatch. 504 tests total.

- 17 new numpy/matrix tests in `test_engine.py` covering basic ndarray formulas, identity matrices, cell references, matmul, linalg operations, 0-D scalar collapse, 1-D arrays, built-in function dispatch, cell display formatting, deep copy isolation, convergence stability, stale matrix cleanup, and circular matrix detection.

- 34 new sandbox tests in `test_sandbox.py` covering `validate_code()` for blocked imports, dunder access, dangerous names, and valid code acceptance.

### Changed

- **Sandbox enabled by default**: `GRIDCALC_SANDBOX` now defaults to enabled. Set `GRIDCALC_SANDBOX=0` to disable (previously required `=1` to enable).

- Added `numpy >= 1.24` and `pandas >= 2.0` as project dependencies. Added `types-Pygments` and `pandas-stubs` as dev dependencies for mypy.

## [0.1.1]

### Added

- **Security sandbox** (`gridcalc/sandbox.py`):

  - AST validation blocks dunder attribute access (`__class__`, `__subclasses__`, `__globals__`, etc.), dangerous names (`eval`, `exec`, `getattr`, `open`, `type`, etc.), and known internal attributes used in sandbox escape chains.

  - Module classification system: safe (numpy, scipy, etc.), side-effect (matplotlib, pandas), and blocked (os, subprocess, socket, pickle, etc.).

  - `load_modules()` imports approved third-party libraries into the formula eval namespace with standard aliases (numpy -> np, pandas -> pd, etc.).

  - Trust gate on file load: files containing code blocks or `requires` prompt the user before executing. Options: approve, formulas only, view code, cancel. Works in both curses (`:o` command) and plain terminal (startup).

  - `GRIDCALC_SANDBOX=1` env var or `sandbox = true` in config to enable checks. Off by default during development; tests run with sandbox enabled.

  - `Grid.jsoninspect()` extracts file metadata (cell/formula counts, code block preview, required modules, blocked module warnings) without executing.

  - `Grid.jsonload()` accepts an optional `LoadPolicy` controlling whether code blocks and modules are loaded.

  - See `docs/security-plan.md` for full threat model and architecture.

- **Configuration file** (`gridcalc/config.py`):

  - TOML-based config via `gridcalc.toml`.

  - Lookup order: `./gridcalc.toml` (CWD, project-local) then `$XDG_CONFIG_HOME/gridcalc/gridcalc.toml` (user-level, defaults to `~/.config/gridcalc/gridcalc.toml`). CWD overrides user config.

  - Settings: `editor` (default editor for `:e`, overridden by `EDITOR` env var), `sandbox` (enable security checks), `width` (default column width), `format` (default number format), `allowed_modules` (pre-approved modules for formulas).

  - See `gridcalc.toml.example` for all options.

- **Third-party module support**:

  - JSON file format extended with `"requires": ["numpy", ...]` field.

  - Modules listed in `allowed_modules` config or file `requires` are imported and injected into the formula eval namespace at startup/load.

  - Formulas can use library APIs directly: `=np.mean(A1:A10)`, `=decimal.Decimal('3.14')`, etc.

- **Circular reference detection**: `recalc()` now detects circular references via two strategies: oscillation detection (values that never stabilize across 100 iterations) and static self-reference detection (formula text containing its own cell name). Circular cells are marked as NaN/ERROR and tracked in `Grid._circular`. The TUI status bar shows "CIRC" instead of "ERR 0" when the cursor is on a circular cell.

- **Visual select mode**: Press `v` to enter visual selection. Arrow keys extend the selection from the anchor cell; selected cells are highlighted in magenta. Press `:` to enter command mode with the selection active. `:f <fmt>` applies formatting to all non-empty cells in the selection. ESC cancels. Range formatting is undoable.

- **Format picker dialog**: `:f` with no argument now opens a modal picker listing all format options (bold, underline, italic, dollar, percent, integer, comma, bar chart, left/right align, general, use global) with descriptions for each. Navigate with arrow keys + Enter, press a key directly, or type a Python format spec (e.g. `,.2f`).

- **Formula libs** (`gridcalc/libs/`): pluggable function libraries for the formula eval namespace. Libs are composable (multiple can be active at once), registered in `libs/__init__.py`, and loaded via `Grid.load_lib()`. Configurable via `libs = ["xlsx"]` in `gridcalc.toml` or `"libs": ["xlsx"]` in the JSON file.

- **xlsx lib** (`gridcalc/libs/xlsx.py`): Excel-compatible functions:

  - Logical: IF, AND, OR, NOT, IFERROR

  - Math: ROUND, ROUNDUP, ROUNDDOWN, MOD, POWER, SIGN

  - Aggregates: AVERAGE, MEDIAN, SUMPRODUCT, LARGE, SMALL

  - Conditional: SUMIF, COUNTIF, AVERAGEIF (with criteria strings like `">5"`, `"<=10"`, `"<>0"`, wildcard `"*"`)

  - Lookup: VLOOKUP, HLOOKUP, INDEX, MATCH

  - Text: CONCATENATE, CONCAT, LEFT, RIGHT, MID, LEN, TRIM, UPPER, LOWER, PROPER, SUBSTITUTE, REPT, EXACT

- **Project review** (`REVIEW.md`).

- **TUI tests** (`tests/test_tui.py`): 47 new tests for `UndoManager` (undo/redo, empty-to-populated transitions, stack limits, style preservation, grid and region undo), `cmdexec` command dispatcher (quit, blank, clear, width, insert/delete row/col, save, format, title commands, unknown commands), and visual-select range formatting (dollar, bold, fmtstr, percent, combined styles, empty-cell skipping, undo, interactive picker) using a mock stdscr.

- 256 new tests (376 total) covering sandbox validation, module classification, module loading, load policies, file inspection, config parsing, config lookup order, integration tests for blocked formulas, policy-aware loading, requires roundtrips, circular reference detection, undo/redo, command dispatch, visual select range formatting, and xlsx mode functions.

- Added `tomli >= 1.0` (conditional, Python < 3.11 only) for TOML config parsing. Python 3.11+ uses stdlib `tomllib`.

### Changed

- **Sparse grid storage**: `Grid` now stores cells in a flat `dict[(col, row) -> Cell]` instead of pre-allocating a 256x1024 array of 262,144 Cell objects. Only populated cells consume memory. A `_CellsProxy` compatibility layer preserves the `g.cells[c][r]` access pattern.

- **recalc() performance**: formula evaluation, cell value injection, and reference fixup now iterate only populated cells instead of scanning the full grid. Typical speedup is 100-200x for sparse sheets (test suite: 22s to 0.11s).

- **Insert/delete/swap row/col**: O(populated cells) via key remapping on the sparse dict, replacing O(NCOL * NROW) element-by-element shifting.

- **Undo/redo**: `save_grid` snapshots only populated cells. Grid-level undo restores via `clear_all()` + replay instead of full-grid iteration. Cell-level undo now records empty-cell state so undo correctly restores emptiness after edits.

- **Cell format type**: `Cell.fmt` changed from `int` (ord values like `ord("$")`) to `str` (`"$"`, `"%"`, `"I"`, etc., or `""` for none). Removes all `ord()`/`chr()` conversions in engine, TUI, and tests.

- **Comma format shorthand**: `:f ,` now formats as comma-thousands with zero decimal places (e.g. `1,234,567`) instead of the previous 6-decimal default. Explicit precision still works (`:f ,.2f` gives `1,234.50`).

- **File format version**: `jsonsave()` now writes `"version": 1` to output. `jsonload()` rejects files with a version higher than the current `FILE_VERSION`. Missing version is treated as 1 (backward compatible).

- **MAXCODE constant**: `cmd_edit` code block truncation now uses the `MAXCODE` constant (8192) instead of the magic expression `MAXIN * 32`.

- **Save deduplication**: `cmd_save` and `cmd_savequit` now share a single `_do_save()` helper for filename resolution, writing, and state update.

- **File inspection moved to sandbox**: `Grid.jsoninspect()` static method moved to `sandbox.inspect_file()`. It had zero Grid state access and only used sandbox types (`FileInfo`, `classify_module`). `engine.py` no longer imports `FileInfo` or `classify_module` -- its only sandbox dependency is `validate_formula` and `load_modules`.

- **Cell formatting moved to TUI**: `Grid.fmtcell()`, `fmt_float()`, and `_insert_commas()` moved from `engine.py` to `tui.py`. `fmtcell` is now a standalone function `fmtcell(cl, cw, global_fmt="")` -- a presentation concern that belongs alongside the display code, not the data model.

- `Grid.jsonload()` signature extended with optional `policy` parameter (backward compatible -- `None` trusts all, matching prior behavior).

- `Grid.jsonsave()` writes `requires` field when present.

- Formula evaluation in `recalc()` runs AST validation before `eval()` when sandbox is enabled.

- Editor command resolution: `EDITOR` env var > config `editor` > `"vi"`.

- Makefile `test` target sets `GRIDCALC_SANDBOX=1` so sandbox tests exercise real checks.

- **Strict mypy**: enabled `strict = true` in mypy config. Added type annotations to all functions, methods, and classes across engine.py, tui.py, config.py, and sandbox.py. Zero mypy errors under strict mode.

- **Renamed project**: pycalc -> gridcalc. Package directory, imports, config filename (`gridcalc.toml`), config paths (`~/.config/gridcalc/`), env var (`GRIDCALC_SANDBOX`), entry point, and all references updated.

## [0.1.0]

Initial release. Pure Python reimplementation of [pktcalc](https://github.com/sa/pktcalc).

### Changed (vs pktcalc)

- Replaced C + pocketpy with pure Python. No compiled dependencies.

- Formula evaluation uses Python's `eval()` directly instead of an embedded pocketpy interpreter. Same formula syntax, same semantics.

- JSON load/save uses Python's `json` module instead of pocketpy's JSON API.

- Build/run via `uv` instead of CMake.

### Preserved

- Full feature parity with pktcalc:

  - Curses TUI with identical keybindings and vim-style command line.

  - JSON file format (files are interchangeable between pktcalc and gridcalc).

  - Python formulas with cell references (`A1`, `$A$1`), range syntax (`A1:A10`), named ranges, and custom code blocks.

  - Vec type for element-wise array arithmetic.

  - Built-in spreadsheet functions: SUM, AVG, MIN, MAX, COUNT, ABS, SQRT, INT.

  - Preloaded math functions: sin, cos, tan, exp, log, floor, ceil, etc.

  - Cell formatting: bold, underline, italic, number formats ($, %, I, *, L, R, G, D), Python format specs (e.g. `,.2f`, `.1%`).

  - Row/column insert, delete, swap, move, and replicate with automatic reference adjustment (relative and absolute refs).

  - Undo/redo (Ctrl-Z / Ctrl-Y) with 64-entry stack.

  - Title row/column locking.

  - Cell point-mode during formula entry (arrow keys insert refs).

  - Color scheme: blue chrome, cyan gutter, green cursor, yellow locked cells, magenta marks, red errors, per-mode status colors.

- 120 pytest tests covering expressions, recalc, vectors, ranges, cell references, JSON round-trips, swap/fixrefs, insert/delete, replicate, formatting, styles, and boundary conditions.
