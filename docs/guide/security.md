# Security

A workbook can carry code. This page says what gridcalc runs, when it asks you, and what it cannot stop.

## What counts as code

| In the workbook | Runs |
|---|---|
| EXCEL and HYBRID formulas | Always. gridcalc's own evaluator runs them, not Python. |
| PYTHON-mode formulas | Once you approve the file |
| The code block (`:e`), and modules the file requires | Once you approve the file |
| A sheet's [solver model](models.md) | Once you approve the file, when you solve |

A JSON file without a `mode` opens in PYTHON mode, so it asks if it has formulas.

## When you open a file

If a file carries code, gridcalc asks before any of it runs. The prompt lists the modules and lets you read the code.

- **Approve** (**Run code** in the desktop app) runs the code.
- **Formulas only** opens the file without its code. PYTHON-mode formulas show `#N/A`.
- **Cancel** does not open the file. The desktop app started with a file name keeps it open without its code.

From the [command line](../reference/cli.md) nothing asks: code runs only with `--trust`, and a solver model only with `--trust` or `--model`.

**Approve only files whose source you trust.** Approval is the real protection. The checks below reduce what bad code can do, but they do not contain it.

## What limits approved code

- **Formulas and the code block** are checked before they run. Known ways to reach files, processes and Python's internals are refused. `numpy` and the standard modules on the safe list offer reviewed functions only.
- **Other modules**, such as `pandas` and `matplotlib`, are not limited. The prompt marks them. Approving one lets the file do anything you can.
- **Solver models** run in a separate process with no network, no file writes outside a private temporary folder, and limits on time and memory. The limits [differ by system](models.md#safety): macOS has the most and Windows the fewest.

## What it does not stop

- The code block and PYTHON-mode formulas have no time or memory limit. They can hang gridcalc or use up memory.
- A new way around the checks. They look for known patterns.

An EXCEL or HYBRID recalculation stops after 30 s, but one very large array can still use a lot of memory.

## Settings

The environment variable `GRIDCALC_SANDBOX=0` turns off the checks **and the question**: code in any file then runs when you open it. In the terminal and on the command line, `sandbox = false` in your config does the same. The desktop app ignores that setting.

Security settings are read from your user config only. A `gridcalc.toml` that comes with a downloaded folder cannot change them ([Configuration](config.md#sandboxing)).

## AI agents

Text in a workbook can try to direct an agent that reads it.

- The [agent panel](ask.md)'s built-in agent has gridcalc's tools only. It cannot read other files or run commands.
- An agent you already have, run over ACP, keeps its own tools, such as a shell. gridcalc cannot limit them.
- `gridcalc-mcp` stays inside its `--root` folder, and edits only with `--write` ([AI agents (MCP)](mcp.md#what-the-agent-may-do)).
