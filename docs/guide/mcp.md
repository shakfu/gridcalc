# AI agents (MCP)

`gridcalc-mcp` lets an AI agent read, calculate, solve and edit workbooks through the [Model Context Protocol](https://modelcontextprotocol.io/). It is in the core install and needs no Excel. It runs as a local process that the agent's client starts, and opens no network port.

To ask from inside gridcalc instead, see [Ask an agent](ask.md).

## Connect a client

For Claude Code, run this in the project that holds the workbooks:

```sh
claude mcp add gridcalc -- gridcalc-mcp            # read and calculate
claude mcp add gridcalc -- gridcalc-mcp --write    # edit files too
```

For a client configured with JSON, name the directory, since a desktop client does not start the server in your project:

```json
{
  "mcpServers": {
    "gridcalc": {
      "command": "gridcalc-mcp",
      "args": ["--root", "/path/to/workbooks", "--write"]
    }
  }
}
```

## What the agent may do

You set the limits when the server starts. No tool can change them.

| Flag | Effect |
|---|---|
| `--root DIR` | The only directory the agent may use. Default: the directory the server starts in. Links that lead outside are refused. |
| `--write` | Adds the editing tools. Without it no tool writes a file. |
| `--models` | Runs sheet models, in a separate process that is [limited](models.md#safety), but no other workbook Python. Covers **every** workbook the agent opens. |
| `--trust` | Runs the Python and the solver models of **every** workbook the agent opens. Use it only on a directory whose files you trust. |

## Tools

| Tool | Does |
|---|---|
| `describe_workbook` | Sheets, used ranges, column widths, the active sheet, names, tables, saved models, warnings. |
| `read_cells` | Values of names, cells or ranges, with formulas, formatted text or formatting on request. |
| `explain_cell` | A cell's formula, what it reads and what reads it; for an error, the cells it started in. |
| `evaluate` | Formulas evaluated against the workbook. |
| `run_cases` | What-if runs: inputs set by name, outputs read, once per case. |
| `solve` | An LP, MIP or QP over cells ([Optimization](optimization.md)). Reports the solution. |
| `goal_seek` | The input that makes a formula reach a target ([Goal seek](goal-seek.md)). |
| `check_workbook` | An `.xlsx` recalculated and compared with the values Excel saved in it ([Checking against Excel](../reference/cli.md#checking-against-excel)). |
| `run_model` | With `--models` or `--trust`: a sheet's PuLP, Pyomo, GMPL, MiniZinc or CP-SAT model ([Cross-tab models](models.md)). |
| `edit_cells` | With `--write`: values and formulas. |
| `edit_model` | With `--write`: a sheet's model text, backend and data items. Runs nothing; lists what would stop the model from running. |
| `run_command` | With `--write`: insert, delete and sort rows, define names and tables, format, fit columns. Takes several at once. |
| `edit_sheet` | With `--write`: renames, deletes or moves a sheet. |
| `create_workbook` | With `--write`: a new `.json` or `.xlsx` file. |
| `undo_edit` | With `--write`: puts the file back as it was before the server's last edit. |

Only the last six change a file.

## Edits and revisions

The file is the shared state, so an edit is saved before its result returns. Every result carries the file's `revision`, a hash of its contents, and an edit must name the revision it is based on.

If the file has changed since, because you or another agent saved it, the edit is refused. The refusal lists the cells that changed, with their old and new values. Workbooks above 100,000 cells are refused without the list.

After an edit, `new_errors` lists formulas that the edit put into error.

The terminal and desktop apps ask before saving over a file that an agent, or any other program, changed since they opened it. They do not reload it: open the file again to see the agent's edits, or have the agent [work on the open workbook](#work-on-the-open-workbook).

An edit to an `.xlsx` that holds content gridcalc cannot write back, such as charts or conditional formatting, is refused with a list of what would be lost ([Import and export](import-export.md)). The agent can save to a new file, or pass `allow_loss`.

## Work on the open workbook

With `--app` the agent uses the workbook open in the desktop app, unsaved changes included, instead of files:

```sh
claude mcp add gridcalc-app -- gridcalc-mcp --app
```

Then set **Agent access** in the app's toolbar:

| Setting | The agent can |
|---|---|
| Off | Do nothing. This is the default, and opening another workbook returns to it. |
| Read | Read, calculate and solve. It cannot call the workbook's own Python functions (`py.`), but formulas that use them recalculate. |
| Edit | Also edit cells, structure and models. |

- The agent cannot save, open other files or change the setting.
- Each edit is one undo step. The cells it changed are outlined until the next change.
- In a workbook with several sheets, an edit must name its sheet, so switching tabs cannot redirect it.
- An edit based on an out-of-date read is refused. If the agent changes a cell while you type in it, the app asks before replacing its change.
- The app shows each new model text and asks before the agent runs it. An unanswered question is a refusal after two minutes.
- Calculations use a copy, so `RAND` and `NOW` can differ from your screen.
- A PYTHON-mode workbook cannot be shared, since its formulas are code.
- One window shares at a time. Agent access is not available on Windows yet.

The connection is a socket in `~/.gridcalc`, which only your user account can open.

## Build a model by chat

```sh
claude mcp add gridcalc -- gridcalc-mcp --write --models
```

Then describe the problem, and ask the agent to lay out the data, write the model with `edit_model` and run it. Without `--models` it can write the model but not run it.

An optimal status shows only that the model as written was solved. Ask the agent to list the constraints it wrote and compare them with your problem.

## Check before you edit

`check_workbook` shows whether gridcalc reproduces Excel's results for a workbook. Run it before the first edit. An edit saves gridcalc's results in the file, so a later check would compare gridcalc with itself and is refused until Excel saves the file again.

## Limits

- One read covers 10,000 cells, and one result 200,000 characters. `check_workbook` lists 50 mismatches and counts the rest.
- Requests run one at a time, and cancelling one does not stop it. A recalculation stops after 30 s, and a model at its timeout.
- `undo_edit` lasts as long as the server process.
