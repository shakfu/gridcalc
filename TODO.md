# TODO

Open tasks, ordered by priority within each section. Resolved items live in CHANGELOG.md.

## Critical

## High

### Agents

- [ ] **The agent panel's `openrouter` and `local` providers ignore `HTTPS_PROXY`.** `http.client` does not read it (`docs/dev/builtin-agent.md`).

- [ ] **The `acp` provider on Windows.** It ends the agent by process group and gives it tools over the Unix socket.

- [ ] **`gridcalc-mcp` ignores a cancellation.** It reads the next message only when the current request ends.

- [ ] **Agent access to the open workbook on Windows.** `gridcalc.live` uses a Unix socket; a named pipe needs its access rights checked (`docs/dev/live-workbook.md`).

### Excel compatibility

- [ ] **Links left at Excel's saved value.** `[1]!Name` (a name in the linked book) and a link read through `INDIRECT` or `OFFSET`. An xlsx saved from JSON has no link parts, since JSON keeps only the cached cells; `save_losses` reports it.

- [ ] **A legacy formula pasted as text becomes dynamic.** It keeps its rule only through copy and fill; pasting its text from the clipboard makes it dynamic. Excel keeps the `@` in the text instead (`docs/dev/excel-corpus.md`).

- [ ] **Real-workbook survey gaps** (`docs/dev/excel-corpus.md`, survey section). By files: conditional formatting (178), data validation (118), comments (50), hyperlinks (30). The reference union `(A1:B2,C1:D2)` does not parse.

### Excel corpus mismatches: about 340 of 79,797 cells (2026-11-16)

- [ ] **Solver precision** (`docs/dev/excel-corpus.md`). `XIRR` (15 cells), `IRR` and `NPV` (12), `ODDFYIELD` (3), `CUMPRINC` (2), `NORM.INV` and `LOGNORM.INV` (2) differ from Excel near 1e-9 relative; gridcalc's roots have the smaller residual. `tests/test_excel_saved_models.py` has a strict xfail for the `XIRR` case, 7e-9 off. `RATE(360,-1000,150000,0,0,0)` is `#NUM!` in Excel, whose iteration fails from a guess of 0; gridcalc converges.

- [ ] **Two spills that collide.** gridcalc lets whichever spills first win. Within one recalc that order follows Python's hash seed, so the winner can change between runs: `H1 =SEQUENCE(5)` against `G5 =SEQUENCE(3,2)` alternates across `PYTHONHASHSEED` 0-7. Excel 16.114 picked the same winner in either entry order (`G3` beat `H1`). Its rule is not yet known.

- [ ] **A whole-column dynamic formula spills the used rows only.** When it fits (anchored in row 1, column empty), Excel fills the rest with the trimmed value, such as 0. Materialising a million cells is too costly; reading them would need virtual spill cells.

- [ ] **`TEXT(1.5,"#.#####00#0")`** is "1.5000" in Excel; the digit rule is not known.

- [ ] **`CODE` of a character outside cp1252** returns its code point. Windows Excel likely gives 63 (`?`); unverified, since only Mac Excel is at hand.

- [ ] **`HYPGEOM.DIST`'s cumulative form** sums one term per success and has no closed form here; a sample of a billion runs that long.

- [ ] **`BESSELJ` order 1 and up, for |x| >= 8,** differs from Excel in the sixth digit. gridcalc's value is the more accurate one.

- [ ] **Record the mismatches that are not engine bugs in `docs/dev/excel-corpus.md`.** Only this file lists them: `TODAY()`, `NOW()` and `RANDARRAY` in templates, `TAN` near pi/2, text saved under a non-US locale (`"23€"`, day-first `"2/3/2023"`), `GEOMEAN.xlsx` (not saved by Excel: its errors are stored as text), `excelcompiler.xlsx` `datetime!B9` (a stale saved value), and `npv.xlsx` (last-bit `NPV` differences, magnified by a subtraction).

### Performance

- [ ] **Evaluator speed on large array formulas.** Sheetpedia `802559d...` holds 7,676 copies of `AGGREGATE(15,6,ROW(H2:H10000)-ROW(H2)+1/(B2:B10000=Q$1)/...)`: about 380M element operations. A full recalc takes 232 s and matches Excel in every cell; under the 30 s limit most give `#CALC!`. At about 0.6 us per element no Python loop fits, so this needs native or vectorised element-wise operators. The C++ entry under Low weighs that.

- [ ] **Evaluator speed on large lambda formulas.** A `LET` over 12,516 rows with `BYROW`, `FILTER` and `MAP` per row (Sheetpedia `846882d...`) loads in 17.1 s, 21.3 s before the linear array `IF` (2026-11-10, no `#CALC!`). It reached the 30 s limit in earlier runs, so a loaded machine can still stop it. Element-wise operators dominated the profile.

- [ ] **OpenXLSX reads about 7 us per cell**: a 1M-cell sheet takes 7 s before any Python runs.

## Medium

### Optimization

- [ ] **Model runs on Linux and Windows are confined less than on macOS.** No OS layer below the audit hook on either: Landlock (Linux 5.13+) is the candidate, unbuilt because it needs raw syscalls through ctypes and could not be tested here. Windows also has no CPU or memory limit for a model, and the pulp, pyomo and gmpl backends have not been run there. `test_address_space_limit_stops_the_child_without_the_parent` runs only on Linux CI (`docs/guide/models.md`, Safety).

- [ ] **`:untable`.** A table cannot be removed. Excel's "Convert to Range" rewrites the formulas that read it as plain ranges; refusing while a formula reads it is the simpler option.

- [ ] **A table item cannot index a cross-tab item.** `:item costs Warehouses Bars` with `Warehouses` a column set is refused; only a range set can index.

- [ ] **Sensitivity for quadratic models.** Withheld today: a QP's duals do not carry the shadow-price reading the report describes. HiGHS does return them, so this is a question of deciding what they mean to a spreadsheet user, not of plumbing.

### Excel compatibility

- [ ] **`FORMULATEXT` of its own cell is `#CIRC!`**; Excel gives the text (`FORMULATEXT.xlsx` `A13`). The function reads no value, so it needs no dependency on the cell.

### Iterative calculation

- [ ] **Re-run the Damodaran models.** They were the case for this (1,515 of 8,002 cells `#CIRC!`), but are not in the working tree. Compare with a tolerance near `iterateDelta`: Excel's saved values depend on how many recalculations it ran.

### Web frontend

- [ ] **Load warnings for the startup file are dropped.** `web.run(path)` loads before the client exists, and no bridge call carries `load_warnings`, so only a later open shows them.

- [ ] **Move row and column (`swaprow`/`swapcol`).** Insert and delete now ship in both frontends; reordering does not. The engine primitives are ready, so this is a `gridcalc/commands.py` entry (which both frontends then get) plus a client gesture -- dragging a header.

- [ ] **Migrate the remaining shareable commands into the registry.** `:width` is the interesting one: the TUI means a uniform width in character cells and the web view means pixels per column, so it needs a decision about what the shared command *is* before it can move. Saving already goes through `loader.save_workbook`; the `:csv`/`:xlsx`/`:pd` load bodies could be shared the same way, with the path prompt left to each frontend.

- [ ] **The code-block / formula-mode surface (`:e`, `:mode`).** The *loading* half is done -- `loader.load_workbook` takes a `LoadPolicy` and `TrustDialog` supplies it, so a HYBRID or PYTHON workbook's code runs once approved. What is still missing is *authoring*: no editor for the `code` block (`:e`) and no way to switch formula mode from the GUI, so those workbooks can be opened and read in the web view but not written there.

- [ ] **Accessibility, and validating the reason web was chosen.** `docs/dev/gui.md` justified the web bet partly on IME/CJK input and accessibility, and neither claim has been tested in a real webview -- only asserted. The grid is absolutely-positioned `div`s with no `role="grid"`/`gridcell`/`aria-rowindex` and a single focusable container, so the assertion is currently unbacked by the implementation too. Add ARIA grid semantics, then verify CJK/IME input on each platform's real webview (the Playwright suite is Chromium -- a faithful proxy, not the production engine).

- [ ] **Full spreadsheet keyboard model.** Missing: PageUp/PageDown, Ctrl+Home/End, Ctrl+arrow (jump to data edge), End, Ctrl+A, Escape, shift+space / ctrl+space (row/column select), F4 (toggle absolute in the editor). Today only `Home` exists (`Grid.tsx`).

- [ ] **Column widths are not refetched after an undo.** `Grid` is keyed by the active sheet's index. An undo that restores widths on the same sheet, or restores a different sheet at the same index, leaves the old `col_widths` on screen. Keying by sheet name fixes the second case.

- [ ] **Open decision: does the web view replace the TUI as the default, or complement it?** (`docs/dev/web.md` §7.) This gates how much of the parity work above is worth doing at all. If it complements -- the TUI stays the power-editing frontend and the web view is the visualize-and-solve companion -- then breadth stops mattering and distribution becomes the next real question instead.

### Performance

- [ ] **A named-input case recalculates about 1.7x slower than GridCraft.** 43.6 ms against 25.3 ms on 18,033 formulas, same run, 2026-11-17 (`docs/dev/comparison.md`). A sweep of 100k cases would take about 73 min against 42 min. Worth it only for sweep-sized workloads; the cost breakdown is under Low > Performance.

  - With `workers=4` a sweep runs 3.3x as many cases per second: 12.2 ms per case of throughput, against GridCraft's 25.3 ms in one process. One case is still 41-44 ms.

  - Compiling each AST to closures measured within noise: 38.2-38.8 ms against 37.8-39.0 ms, with 99.9% of nodes compiled (`docs/dev/261110-perf.md`). Trimming `run` and `_recalc_topo` also measured within noise. Running repeated formulas as one numpy pass would reach 20% of this model: the other 80% is a row-to-row recurrence. One case has no known next step.

- [ ] **Whole-column fill down writes a million rows.** Fill down (`Api.fill`) over a header-selected column writes every row, as Excel does. Correct but slow on Excel's grid.

- [ ] **The solver expands a whole-column range cell by cell.** `_precedents` (`opt.py`) goes through `extract_refs`, one key per cell.

- [ ] **A far cell makes PYTHON-mode ranges read a million rows.** One cell near row 1048576 sets the used extent, so a range over `TRIM_CELLS` (`_expand_ranges`, named-range injection) reads every position to it. EXCEL and HYBRID ranges read only stored cells.

- [ ] **Undo memory is bounded by entry count, not size.** A structural entry copies every sheet's cells: 6.4 MB on a 3-sheet workbook with 25k cells, so 64 entries can hold about 400 MB. Cap the stack by bytes if real workbooks reach that.

### Refactoring & code quality

- [ ] **Undo gaps.** `:e` code edits, `:opt def`/`:opt undef` and `:width` (web `set_col_width`) record no undo entry. A workbook-level undo also reverts any width change made after its snapshot.

### xlsx styles

- [ ] **No command sets a font, fill, border, alignment or merge;** they arrive only from a file.

- [ ] **Hidden rows.** Neither view hides them, and no command hides or filters one. `SUBTOTAL` and `AGGREGATE` already read them (`docs/dev/hidden-rows.md`).

- [ ] **Row heights and rotation are not drawn.** Neither view draws row heights, and the web view does not draw rotation. Variable row heights need the web grid's row positions as a prefix sum over 1M rows.

- [ ] **Pattern and gradient fills, diagonal borders and font effects** (superscript, outline, shadow) are not modelled; saving over a file with them still asks.

- [ ] **Clearing a cell drops its formatting.** It keeps its `xstyle` but drops bold, italic, underline and number format. Excel keeps all of them.

- [ ] **Merged areas.** Selecting or editing inside one treats each cell separately.

- [ ] **Open the styled output in Excel:** run `scripts/style_check.py` (`docs/dev/excel-check.md`).

### Security

- [ ] **No run-time limit in PYTHON mode.** EXCEL and HYBRID formulas are capped at 8192 characters and 64 nesting levels, and a recalc stops after `RECALC_TIME_LIMIT` (see CHANGELOG). `=sum(range(10**12))` in an approved PYTHON-mode file still hangs: `eval` cannot be interrupted without a thread or a signal.

### Documentation & infrastructure

- [ ] **Check the prior art for named-input/output runs before claiming the feature is distinctive.** SharePoint Excel Services published named cells as parameters, Coherent Spark marks I/O names by prefix (`Xi_`/`Xo_`, unverified), and `formulas` compiles a workbook into a callable with `compile(inputs, outputs)`. gridcraft-cli can script it with `run --cmd`, reading a name through `formulas.evaluate`. Its `cell.set` ignores a name and writes the active cell with exit 0. `--print` and `range.setValues` reject names, an error output exits 0, and text inputs starting with `=` become formulas. pycel takes addresses only; names must be resolved through `excel.defined_names`, which needs openpyxl < 3.1. Corpus and timing results, 2026-11-07: `docs/dev/comparison.md`. If the checks below pass, gridcalc's case rests on the CLI, exit codes and correctness, and the docs should say that.
  - [ ] Check the Spark convention against its documentation.

  - [ ] Find out whether gridcraft-cli's `--script` can reset state between cases.

- [ ] **Build the docs site in CI.** The site itself is done (`mkdocs.yml`, 30+ pages under `docs/`, `make docs` / `docs-serve` / `docs-deploy`), and publishing stays a deliberate manual `make docs-deploy` -- the Makefile says why. The gap is that `ci.yml` never runs `mkdocs build --strict`, so a broken cross-reference between pages lands on `main` and is only found by whoever next deploys. Adding the `docs` group and one `make docs` step to CI is the whole fix; it does not commit or push anything.

- [ ] **CI runs part of the test suite.** `web-qa` (`tsc`, vitest), the `tty` suite and the `browser` suite never run in CI. The build job builds a wheel but tests the editable install. CI lint omits `scripts/`.

- [ ] **The wheel matrix stops at cp313 while the classifiers claim 3.14.** A 3.14 user installs the cp312-abi3 wheel, which CI tested only on 3.12. `build-abi3.yml` calls those wheels build-only, yet five were published with 0.6.0.

- [ ] **Windows on 3.15 is excluded.** `windows-curses` 2.4.2 has no cp315 wheel and no sdist, so `pip install gridcalc` fails there ([PyPI](https://pypi.org/project/windows-curses/#files)). When a cp315 wheel ships, drop the `exclude` in `ci.yml` and `cp315-win*` from `CIBW_SKIP` in `build-publish.yml`.

## Low

### Optimization

- [ ] **More model backends: CVXPY and NEOS.** Undecided whether either is wanted (`docs/dev/crosstab-model.md`). CVXPY solves in-process, so it would confine like the builtin backend. NEOS sends the workbook's data to a third-party server and needs network access, which every backend denies; it would need consent on each solve.

- [ ] **pyminizinc as a second MiniZinc driver, beside `minizinc` on PATH.** [pyminizinc](https://pypi.org/project/pyminizinc/) 0.1.0 links libminizinc 2.11 in-process and bundles Gecode and Chuffed. Its `run(args, model)` takes the `minizinc` command line, so `minizinc.py` stays as is; only the `mzn()` call in `_modelchild.py` and `minizinc_solvers()` would change. Keep PATH first: the wheel has no COIN-BC, and Gecode took 70 s on the beer model against CBC's 1 s. Open points:
  - It requires Python 3.12+; gridcalc supports 3.10+.
  - Import it before `_audit` is installed.
  - Never pass `--<solver>-dll`: it names a library to `dlopen`.
  - `minizinc_solvers()` would load libminizinc into the parent; it could run in the child instead.

- [ ] **Integer + quadratic together.** HiGHS does not support integrality with a Hessian. Currently the combination is simply refused.

- [ ] **HiGHS wheel size and build time.** Linux x86_64, Linux aarch64 and Windows AMD64 wheels build and pass the suite, including `test_opt.py` (Build and Publish run 34385123899). Build time and wheel size are unmeasured. `highs_extras` must stay a static lib -- the shared build dlopens it at runtime, which will not work from inside a wheel.

### Web frontend

- [ ] **Light theme.** `styles.css` is a single dark `:root` with no `prefers-color-scheme` support, and a few hex values leak out of it into component props (`ChartDialog.tsx` hands literal colours to Recharts; `SweepDialog.tsx` already uses CSS variables, so that is the pattern to follow). A light-mode user currently gets a forced dark app.

- [ ] **Viewport fetch cost.** `viewport()` fires per scroll event, coalesced only by in-flight dedup (`Grid.tsx`). No debounce and no client-side block cache, so fast scrolling issues a round trip per frame, newly-scrolled rows stay blank until each returns, and scrolling back refetches from scratch. Not urgent in-process on a 256x1024 sheet; an LRU of fetched blocks is the cheap fix when it bites. `docs/dev/web.md` §5e.

- [ ] **Distribution (P3).** Frozen, signed, double-clickable builds for macOS/Windows/Linux around pywebview plus the C++ extensions, and per- platform manual QA of clipboard/IME/rendering. `docs/dev/web.md` §5b calls this the most underestimated cost in the plan; budget it as its own project, not a task. Only worth starting once the web-or-TUI default decision (Medium > Web frontend) is answered.

- [ ] **The bridge is described three times by hand.** `bridge/types.ts`, `bridge/mock.ts` and `_MOCK_BRIDGE` in `tests/integration/test_web_bundle.py` are maintained separately. The mocks return source text where `viewport`, `copy` and `search` return values, do not model sheet undo, and differ on `chart_data` and `fill` edge cases. Add a contract test that checks each `Api` method's return keys and types against one schema.

### Performance

- [ ] **Remaining range scans in criteria and lookup functions.** `SUMIF`, `COUNTIF`, the `*IFS` family, exact `MATCH`, `VLOOKUP`, and forward `XLOOKUP`/`XMATCH` use the memos on a shared `Vec` (see CHANGELOG). Still scanning per consumer: `HLOOKUP`, last-to-first `XLOOKUP`/`XMATCH`, approximate matches, text and wildcard criteria, and the database functions. `SUMIF` over 1000 cells still costs about 60 us: one pass builds the hit list and one collects the matched numbers. A sorted copy with `bisect` could make approximate matches logarithmic; not measured.

- [ ] **A full `recalc()` rebuilds the dependency graph.** 2.2-2.9 us per formula (as below, a full recalc of 20k scalar formulas, `docs/dev/ironcalc.md`), the largest piece of a full recalc. Undo, sort, the CLI and the solver's apply step write cells directly and rely on the rebuild (`docs/dev/topological.md`). Skipping it needs each of them to write through `setcells_bulk`, or to pass a dirty set. Undo gains less: `Cell.copy_from` drops the AST, so a restored cell is re-parsed.

- [ ] **A function call costs 2-3 us before its body runs.** `_eval_call` lowers the name four times, checks LET locals and named lambdas before the builtins, and reads `_param_info` twice. Resolve the name once and look the builtin up first when no LET scope is open.

- [ ] **Recalc loop remainder.** Kahn ordering, the loop body, the result store and the spill check total about 2.5 us per formula. No single change is worth more than 0.5 us: Kahn allocates a default empty set and an intersection set per cell, the loop slices `text[1:]` per formula to validate the AST cache, and `_apply_spill` runs for scalar results.

- [ ] **C++ is not justified for the evaluator or the function library.** `evaluate()` is 13-41% of a full recalc, so a C++ tree walker with zero cost gains at most 1.2-1.7x. Scalar function bodies are 1-11% of a formula's cost, so porting `libs/xlsx.py` gains less. IronCalc's 0.4-0.8 us per formula, against 6-8 us here, needs the cell store, graph and values native too: `engine.py` and `formula/`, about 6k lines. PYTHON mode and `py.*` read that store from Python, and `RAW_ARG_FUNCS` receive `env` and AST nodes, so both must stay Python-visible. Reconsider for workbooks past about 1M formulas, or a loop that runs a full recalc per iteration. If native code is added, use C++: nanobind and CMake already build `_core.cpp` and `_opt.cpp`.

### Refactoring & code quality

- [ ] **`Cell.ast` cache invalidates by text equality.** For very large sheets where many formulas share text, hashing the text would cut cache lookups; not a priority but worth measuring.

- [ ] **Confirm whether a row insert on one sheet shifts a 3D reference.** gridcalc leaves `Jan:Mar!B2` unchanged. The `3d-1` hand check in `docs/dev/excel-check.md` settles it.

- [ ] **`IMSQRT("-4")` keeps no residue.** Excel computes it in polar form and gives `1.22464679914735E-16+2i`; gridcalc gives `2i` (`misc-2`). Matching the residue is probably not worth it.

- [ ] **`deps` over-approximates a shadowed named range.** When a `LET` name shadows a real named range the range stays recorded as a dep -- safe, just an occasional extra recalc; tighten only if it ever matters. (`LAMBDA`, the higher-order helpers, and true spill all shipped -- see CHANGELOG.)

### Features

- [ ] **Reconsider polars for DataFrame cells.** pandas backs `pd.DataFrame` formulas and `:pd`. Polars has no index, which matches how gridcalc reads a frame (shape, column names, cell access, row iteration). Measured 2026-09-17 on macOS arm64, polars 1.44.2 against pandas 3.0.5:

  - Warm import: about 75 ms against 200-230 ms.

  - Installed: 164 MB against 73 MB for pandas plus numpy. numpy stays for ndarray cells, so `[extras]` would grow to about 188 MB.

  - Python: one abi3 wheel for 3.10+; pandas 3 needs 3.11+.

  Costs of switching:
  - Strict column dtypes. `pl.DataFrame({"a": [1, 3.5]})` raises, so `objedit` literals break, and range-to-frame conversion needs a coercion rule for mixed columns.

  - `null` exists alongside NaN, so `cmd_view`'s `pd.isna` check changes.

  - polars needs a `SIDE_EFFECT_MODULES` entry: `read_csv` takes URLs and `pl.plugins.register_plugin_function` loads a native library.

  - `pd.` workbooks break: `examples/example.json`, 11 tests, `docs/guide/formulas.md`.

  Decide first whether DataFrame growth means a richer formula API or grid integration (range to frame, spilling a frame), and whether frames get their own extra.

- [ ] **TUI keybindings system -- v2 generalisations.** All five contexts are wired (`grid`, `entry`, `visual`, `cmdline`, `search`) with curated action vocabularies; see `docs/keybindings.md`. Outstanding gaps for a future iteration: (a) **Removing hardcoded defaults.** `[keys.<ctx>] cancel = []` currently does *not* unbind Esc, because the hardcoded fallback chain still matches `ch == 27`. To make unbind work, the hardcoded chain has to migrate fully into `DEFAULT_KEYMAP` and the contexts must dispatch only via the action lookup. Mechanical but tedious. (b) **Bind-to-`:command`.** The action vocabulary is fixed at module load time. If users want `[keys.grid] save = [...]` where "save" runs `:w`, the schema has to grow a way to carry the command text alongside the key spec, and an `exec_command`-style action that takes parameters. Out of scope until someone asks. (c) **Pick-mode actions in entry.** The `KEY_UP`/`KEY_DOWN` cursor-pick sub-mode in `entry` is too tangled with local state to expose as actions today. Refactor it to a small state machine before binding it. (d) **Keymap warnings are erased.** They print inside the alternate screen, and the first draw clears them.

- [ ] **xlsx interop level (c) for HYBRID and PYTHON mode.** EXCEL mode round-trips formulas today: `Grid.xlsxsave` emits kind `'f'` with the formula text and a cached value, and `_core.xlsx_write` sets `cell.formula()`. The remaining gap is the other two modes, whose syntax (`**`, list comprehensions, `py.*`) is not Excel grammar -- they still export values. Closing it needs a serialiser from the gridcalc AST to Excel-grammar text, and is only worth it for the subset that has an Excel equivalent.

- [ ] **Migration tool `gridcalc migrate file.json`.** Attempts to upgrade a PYTHON-mode file to HYBRID by reparsing each formula with the EXCEL grammar and reporting the unparseable ones.

- [ ] **Visual-select operations.** Extend beyond `:f` -- support `:b` (blank range), `:dr`/`:dc` (delete selected rows/cols), `:r` (replicate into selection), copy/paste within selection.

- [ ] **System clipboard -- follow-ups.** Core integration and RFC 4180 quoting are done (see CHANGELOG). Remaining: verifying the Windows/Linux backends (`wl-clipboard`/`xclip`/`xsel`, `clip`/ `Get-Clipboard`) on real hardware -- developed on macOS against a fake backend.

- [ ] **Mouse support** (curses mouse events for cell selection and scrolling).

- [ ] **Plugin interface.** Allow third-party packages to register custom functions, commands, and cell formats via entry points or a plugin API.

### Security

- [ ] **Process isolation for PYTHON-mode recalc.** Only worth building if running untrusted workbook code becomes a supported feature; `LoadPolicy.formulas_only()` is the current answer everywhere but the TUI trust prompt. Buys a resource ceiling on every platform but filesystem confinement mainly on Linux. HYBRID's `py.*` gateway is a separate decision -- it is called mid-expression from the evaluator in the parent.

### Documentation & infrastructure

- [ ] **Review the areas REVIEW.md did not cover.** `libs/xlsx.py`; solver, goal seek and the C++ extensions; TUI, web `Api` and React client; packaging (sdist and wheel contents).

- [ ] **EXCEL grammar reference page.** Operators, precedence, error values, the function library, mode semantics. Add it to the docs site.

- [ ] **Pin GitHub Actions to commit SHAs.** `checkout@v7`, `cibuildwheel`, `setup-bun@v2`, `codecov@v5` and `pypi-publish@release/v1` are movable tags, used in jobs with `id-token: write`.

- [ ] **The Makefile `.PHONY` list and `help` omit targets.** Missing: `test-tty`, `test-web`, `test-stdlib`, the `web-*` targets and `bench`.
