# Desktop app (web frontend)

An editable grid in a native desktop window, driven by the same engine as the terminal app. The engine runs in-process on CPython -- keeping the C++ extensions -- and a [pywebview](https://pywebview.flowrl.com/) window renders a viewport over it, calling Python directly across the `js_api` bridge. There is no server, no port, and no HTTP.

Both frontends read and write the same files, format cells through the same code, and share most of the `:` command set through a [frontend-neutral registry](https://github.com/shakfu/gridcalc/blob/main/src/gridcalc/commands.py), so `:sort` in the terminal and `Sort rows` in the palette are one implementation rather than two that drift. A conformance test fails if either frontend loses a shared command.

```sh
pip install 'gridcalc[web]'
gridcalc-web                    # demo workbook, or: gridcalc-web book.json
```

!!! note "From a source checkout, build the UI bundle first"

```text
`make web-build` compiles the React client into `src/gridcalc/web/static/index.html`, which `gridcalc-web` loads. It is a build artifact and is not in git, so a checkout that has not run it exits with a message telling you to. Released wheels and sdists ship the bundle already built -- `make wheel`/`make sdist` and every CI build job compile it first, and the release pipeline fails if a distribution is missing it.
```

## Editing

In-cell and formula-bar editing, keyboard navigation, rectangular selection by drag or shift-click, and clicking a row or column header to select the whole line. Copy/cut/paste (formula references adjust, `$` absolutes do not; a paste that would run off the sheet is refused), fill down and right, undo/redo, insert and delete rows and columns sized to the selection. Dragging the fill handle from a block of several rows or columns repeats the block. Sheets can be added, renamed, deleted, and reordered, and undo reverses each; deleting asks first. Column edges drag to resize and the width is saved with the workbook. A status bar reports the selection's aggregates and an unsaved-changes marker; closing or opening a workbook over unsaved work asks first.

**Formula point mode** works as it does in the terminal: while typing a `=` formula, clicking or dragging on the grid inserts the reference at the caret.

**Formula completion**: typing a function, defined name, table or sheet name in a formula opens a list under the editor. Near the bottom or right edge of the view it moves up or left to stay visible. Inside `Table[` it lists the table's columns and items. Up and Down select, Tab or a click inserts, Escape closes the list, and Enter commits the formula as typed. Inside a call, the function's signature shows with the current argument marked.

## Command palette and find

**Ctrl-K opens a command palette** over the whole command set, matched on subsequences (`fld` finds `Fill down`). It is the home for commands no menu would justify -- column width, named ranges, sort, formula mode, freeze panes, manual recalculation -- and prompts for arguments the way the `:` line does.

**Ctrl-F** finds text *or computed values*, so a formula is findable by its result as well as its source.

## Optimization

This is where the desktop app goes past the terminal. `Optimize` reads a model off a selected block or loads one saved in the workbook (the same models `:opt run` executes), solves it, and then **paints the result onto the sheet**: the objective, the decision cells, and each constraint marked binding or slack, with shadow prices and RHS ranging in the hover text. A shadow price means considerably more sitting on the constraint row it belongs to than in a column of cell references.

`Goal Seek` and a parametric `Sweep` -- the objective plotted against a constraint's right-hand side, breakpoints marked -- round it out.

## Cross-tab models

For a model written as text -- PuLP, Pyomo, GMPL, MiniZinc or CP-SAT over named ranges and tables, as SolverStudio runs them -- the Data menu has three entries ([guide](guide/models.md)):

- **Model Editor** opens a panel beside the grid: the sheet's model in a code editor with highlighting, a backend selector, **Solve** and **Cancel**, the model's problems, and its output as it runs. The solve runs in the background, so the grid stays usable. A failed run puts the cursor on the failing line.

- **Show Model** outlines each data item on the sheet and labels it, such as `costs[Warehouses,Bars]`.

- **Data Items** lists the items with their ranges and problems, makes the selection or a table's rows one, and goes to an item's range on any sheet.

`gridcalc-web example_crosstab.json` opens a worked one: PuLP's beer distribution problem.

![The desktop app: the Optimize dialog reporting an optimal solve with shadow prices and RHS ranging](media/webview.png)

*`gridcalc-web example_lp.json` after `Optimize`: the decision cells are green on the sheet behind the dialog, and the constraint table carries the shadow prices and the range each right-hand side may take before the basis changes.*

## Ask an agent

**Data > Ask an Agent** opens a panel in which an AI model reads and edits the open workbook. Cells it changes are outlined, and one undo takes back a turn ([guide](guide/ask.md)).

## Workbooks that carry code

A JSON workbook can hold a Python code block, and HYBRID and PYTHON mode formulas call into it. A JSON or xlsx workbook can also hold a solver model; it runs in a separate, restricted process, but only once the file is approved. Opening one is a decision, not a default: the file loads *formulas only*, and a dialog reports what it would run -- the cell and formula counts, the modules it names split by how much is known about each, and the code itself. Nothing has been executed to produce any of that; the file is parsed, not run.

A PYTHON-mode workbook raises the dialog even without a code block, because its formulas are Python.

Three answers. **Run code** loads it and the sheet recalculates against it. **Formulas only** leaves it withheld, and cells that call into it keep their error state. In a PYTHON-mode workbook it also leaves every formula unevaluated. **Cancel** loads nothing at all -- or, for a workbook named on the command line, leaves the formulas-only view already on screen. Modules that no list classifies need a second, separate answer: approving the file vouches for what the lists know about, and an unclassified module is unreviewed rather than known-safe. See [Security](guide/security.md); the terminal app asks the same question at its own prompt.

Turning the sandbox off with `GRIDCALC_SANDBOX=0` removes the question along with the protection: the code loads unasked, as it does in the terminal. The desktop app ignores `sandbox` in the config.

## Not there yet

The object editor for Vec/ndarray/DataFrame cells, code-block editing (`:e`), pandas import/export, and `:move`/`:replicate`.
