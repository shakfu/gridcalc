# Quick tour

Cells hold a number, a label (any string not prefixed with `=`), or a formula (prefixed with `=`). Arrow keys move; `Enter` commits and moves down; `Tab` commits and moves right. While a formula is typed, the bottom line lists matching functions, names, sheets, tables and table columns, or the signature of the call being typed, and `Tab` first completes an unfinished name.

This guide shows the terminal frontend, but the model, formulas, file format, and most commands are the same in the [desktop app](desktop.md).

![The terminal app: a sales report with IF/MATCH formulas, named ranges, and two spilled array results](media/terminal-large.png)

*`gridcalc example_excel.json`, one of the [shipped examples](index.md). The top line is the formula bar; `[EXCEL]` on the right is the file's formula mode.*

```text
        A          B          C
1  Revenue   Cost       Margin
2  1000      600        =(A2-B2)/A2*100      <- formula
3  1200      700        =(A3-B3)/A3*100
4  Total     =SUM(B2:B3) =AVG(C2:C3)
```

## The command line

Press `:` for the command line. The basics:

| Command | Purpose |
|---|---|
| `:w [file]` | save; the extension picks the format (`.json`, `.xlsx`, `.csv`) |
| `:o file` | open a workbook; the extension picks the reader (`.json`, `.xlsx`, `.csv`) |
| `:q`, `:q!` | quit (asks about unsaved changes), force-quit |
| `Ctrl-C` | same as `:q` |
| `:e` | edit the workbook's Python code block in `$EDITOR` |
| `u`, `Ctrl-R` | undo / redo |
| `v` | enter visual selection mode (then `y` yanks, `p` pastes) |
| `/text` | search (`n`/`N` to cycle matches) |
| `>` | go to a named cell (e.g. `> AA10`) |

The full set is in the [command reference](reference/commands.md). Movement, sheet and prompt keys can be changed: see [Keybindings](keybindings.md).

## Where to go next

- [Formula modes](guide/modes.md) -- pick strict Excel, Excel plus Python, or full Python for a workbook.

- [Formulas](guide/formulas.md) -- syntax, the function library, named ranges, and the per-workbook code block.

- [Multi-sheet workbooks](guide/sheets.md) -- tabs, cross-sheet references, and what the dep graph does with them.

- [Optimization](guide/optimization.md) -- define an LP, MIP, or QP in the sheet and solve it.

- [Ask an agent](guide/ask.md) -- have an AI model build or change the sheet, with `:ask`.

- [Cross-tab models](guide/models.md) -- write a PuLP, Pyomo, GMPL, MiniZinc or CP-SAT model over named ranges and tables; `gridcalc example_crosstab.json` is a worked one.
