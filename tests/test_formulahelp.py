"""Formula entry assistance (`gridcalc.formulahelp`)."""

import pytest

from gridcalc.engine import Grid, Mode, NamedRange, Table
from gridcalc.formula.parser import parse
from gridcalc.formulahelp import complete, functions, hint


@pytest.fixture
def g():
    grid = Grid()
    grid.mode = Mode.EXCEL
    grid._apply_mode_libs()
    grid.names = [
        NamedRange(name="Rate", c1=0, r1=0, c2=0, r2=0),
        NamedRange(name="TaxRate", c1=1, r1=0, c2=1, r2=0),
    ]
    return grid


def names(h):
    return [c.name for c in h.candidates]


# -- the function table --


def test_every_builtin_has_a_signature(g):
    funcs = functions(g)
    assert len(funcs) > 450
    assert funcs["VLOOKUP"][0] == ("lookup", "table", "col_idx", "[approx]")
    assert funcs["SUM"][0] == ("x", "...")
    assert not [n for n in funcs if n.startswith("_") or n != n.upper()]


def test_a_raw_argument_function_hides_its_environment(g):
    assert functions(g)["OFFSET"][0] == ("...",)


def test_special_forms_are_listed(g):
    assert {"LET", "LAMBDA"} <= set(functions(g))


def test_python_mode_keeps_python_spelling():
    funcs = functions(Grid())
    assert "round" in funcs and "sin" in funcs and "SUM" in funcs
    assert "VLOOKUP" not in funcs


def test_a_python_constant_is_complete_input():
    g = Grid()
    assert hint(g, "=e").candidates == ()  # math.e, though `enumerate` and `exp` match
    assert [c.name for c in hint(g, "=ex").candidates] == ["exp"]


# -- candidates --


def test_a_prefix_lists_matching_functions_in_order(g):
    h = hint(g, "=SUMI")
    assert names(h) == ["SUMIF", "SUMIFS"]
    assert h.start == 1
    assert h.candidates[0].insert == "SUMIF("
    assert h.candidates[0].signature.startswith("SUMIF(")


def test_matching_ignores_case(g):
    assert names(hint(g, "=vloo")) == ["VLOOKUP"]


def test_defined_names_are_candidates(g):
    h = hint(g, "=A1*Ta")
    assert names(h) == ["TAKE", "TAN", "TANH", "TaxRate"]
    assert h.start == 4
    assert h.candidates[-1].kind == "name"
    assert h.candidates[-1].insert == "TaxRate"


@pytest.mark.parametrize(
    "text",
    [
        "=Rate",  # a defined name, though RATE is a function
        "=A1+LOG1",  # a cell reference, though LOG10 is a function
        "=TRUE",
        '="VLO',  # inside a string
        "=Sheet1!SU",  # a sheet member
        "=A1:SU",
        "VLOO",  # a label
        "=",
        "=1+",
    ],
)
def test_nothing_is_offered(g, text):
    assert hint(g, text).candidates == ()


def test_a_caret_inside_a_word_offers_nothing(g):
    assert hint(g, "=SUMIF", 3).candidates == ()


def test_an_existing_parenthesis_is_not_doubled(g):
    h = hint(g, "=VLOO(A1)", 5)
    assert h.candidates[0].insert == "VLOOKUP"


# -- the enclosing call --


@pytest.mark.parametrize(
    ("text", "name", "active"),
    [
        ("=VLOOKUP(", "VLOOKUP", 0),
        ("=VLOOKUP(A1, B1:C9,", "VLOOKUP", 2),
        ("=vlookup(A1, B1:C9, 2, 0", "VLOOKUP", 3),
        ('=IF(A1>0, "a,b", ', "IF", 2),  # a comma in a string
        ("=SUM({1,2},", "SUM", 1),  # commas in an array constant
        ("=SUM((1+2),", "SUM", 1),
        ("=SUM(1,2,3,4", "SUM", 1),  # variable arguments stay on `...`
        ("=IF(SUM(A1:A3)>0, ", "IF", 1),  # a closed inner call
        ("=XLOOKUP(A1, INDEX(B:B, 2,", "INDEX", 2),
        ("=LET(x, 1, y, 2, ", "LET", 2),
        ("='My (Sheet'!A1+SUM(1,", "SUM", 1),  # a parenthesis in a quoted sheet name
    ],
)
def test_call_and_active_argument(g, text, name, active):
    call = hint(g, text).call
    assert (call.name, call.active) == (name, active)


def test_an_argument_past_the_last_has_no_active_parameter(g):
    assert hint(g, "=PMT(1,2,3,4,5,6").call.active == -1


def test_no_call_outside_a_function(g):
    assert hint(g, "=A1+").call is None
    assert hint(g, "=SUM(A1)+").call is None
    assert hint(g, "=NOSUCH(1,").call is None


def test_candidates_and_call_together(g):
    h = hint(g, "=IF(A1, VLOO")
    assert names(h) == ["VLOOKUP"]
    assert h.call.name == "IF"


def test_the_caret_bounds_what_is_read(g):
    h = hint(g, "=IF(A1, SUM(B1, B2))", 8)
    assert (h.call.name, h.call.active) == ("IF", 1)


# -- Tab --


def test_a_unique_candidate_is_inserted_with_its_parenthesis(g):
    assert complete(g, "=A1+vloo")[0] == "=A1+VLOOKUP("


def test_several_candidates_extend_to_their_common_prefix(g):
    text, h = complete(g, "=SUMP")
    assert text == "=SUMPRODUCT("
    text, h = complete(g, "=COUNTI")
    assert text == "=COUNTIF"
    assert names(h) == ["COUNTIF", "COUNTIFS"]


def test_a_whole_function_name_gets_its_parenthesis(g):
    assert complete(g, "=countif")[0] == "=COUNTIF("  # though COUNTIFS also matches


def test_no_extension_leaves_the_text(g):
    assert complete(g, "=S")[0] == "=S"
    assert complete(g, "=Rate")[0] == "=Rate"
    assert complete(g, "=ZZZ")[0] == "=ZZZ"


# -- tables and structured references --


@pytest.fixture
def tg(g):
    # B2:D6 on Sheet1: a header row, then data.
    g.tables = [Table("Sales", g.sheets[0].name, 1, 1, 3, 5, ["Region", "Amount", "Price [USD]"])]
    return g


def test_a_table_name_is_a_candidate_that_opens_a_bracket(tg):
    h = hint(tg, "=SUM(Sa")
    sales = next(c for c in h.candidates if c.name == "Sales")
    assert (sales.kind, sales.insert) == ("table", "Sales[")


def test_a_whole_table_name_is_complete_input(tg):
    assert hint(tg, "=Sales").candidates == ()


def test_columns_and_items_inside_the_bracket(tg):
    h = hint(tg, "=SUM(Sales[")
    assert h.start == len("=SUM(Sales[")
    assert [c.name for c in h.candidates] == [
        "Region",
        "Amount",
        "Price [USD]",
        "#All",
        "#Data",
        "#Headers",
        "#Totals",
        "#This Row",
    ]
    assert h.call.name == "SUM"  # the enclosing call is still reported


def test_a_column_prefix_ignores_case(tg):
    assert [c.insert for c in hint(tg, "=Sales[am").candidates] == ["Amount]"]


def test_an_item_prefix(tg):
    assert [c.name for c in hint(tg, "=Sales[#T").candidates] == ["#Totals", "#This Row"]


def test_a_column_name_is_escaped(tg):
    assert complete(tg, "=Sales[Pr")[0] == "=Sales[Price '[USD']]"
    assert [c.name for c in hint(tg, "=Sales[Price '[").candidates] == ["Price [USD]"]


def test_a_nested_item_reads_the_outer_table(tg):
    text = complete(tg, "=Sales[[#This Row],[Am")[0]
    assert text == "=Sales[[#This Row],[Amount]"
    parse(text[1:] + "]")


def test_the_this_row_shorthand_offers_columns_only(tg):
    h = hint(tg, "=Sales[@", cell=(2, 3))
    assert [c.insert for c in h.candidates] == ["@Region]", "@Amount]", "@Price '[USD']]"]


def test_a_bare_bracket_reads_the_table_holding_the_cell(tg):
    assert complete(tg, "=[@Am", (2, 3))[0] == "=[@Amount]"
    assert hint(tg, "=[@Am", cell=(9, 9)).candidates == ()  # outside the table
    assert hint(tg, "=[@Am").candidates == ()  # no cell given


def test_an_unknown_table_offers_nothing(tg):
    assert hint(tg, "=Nope[").candidates == ()


def test_a_closing_bracket_already_typed_is_not_doubled(tg):
    assert hint(tg, "=Sales[Am]", 9).candidates[0].insert == "Amount"


def test_commas_inside_a_reference_do_not_advance_the_call(tg):
    assert hint(tg, "=SUM(Sales[[#Data],[Amount]], ").call.active == 1


def test_a_quote_in_a_column_name_does_not_open_a_string(tg):
    tg.tables[0].columns.append("It's")
    assert [c.insert for c in hint(tg, "=Sales[It''s").candidates] == ["It''s]"]
    assert hint(tg, "=SUM(Sales[It''s], ").call.active == 1


def test_completed_references_parse(tg):
    for text in ("=Sales[Am", "=Sales[#Tot", "=Sales[Pr"):
        parse(complete(tg, text)[0][1:])


# -- the code block's functions --


CODE = 'def double(x, times=2):\n    "Multiply x."\n    return x * times\n'


def test_hybrid_code_functions_complete_as_py_calls():
    g = Grid()
    g.mode = Mode.HYBRID
    g._apply_mode_libs()
    g.code = CODE
    g.recalc()
    h = hint(g, "=py.dou")
    assert [(c.name, c.insert) for c in h.candidates] == [("py.double", "py.double(")]
    assert h.candidates[0].signature == "py.double(x, [times])"
    call = hint(g, "=py.double(1, ").call
    assert (call.name, call.active, call.summary) == ("py.double", 1, "Multiply x.")


def test_python_code_functions_complete_by_name():
    g = Grid()
    g.code = CODE
    g.recalc()
    assert "double" in [c.name for c in hint(g, "=dou").candidates]
    assert hint(g, "=double(").call.params == ("x", "[times]")


def test_code_functions_follow_the_code_block():
    g = Grid()
    g.mode = Mode.HYBRID
    g._apply_mode_libs()
    g.code = CODE
    g.recalc()
    g.code = ""
    g.recalc()
    assert hint(g, "=py.dou").candidates == ()


def test_untrusted_code_offers_no_functions():
    g = Grid()
    g.code = CODE
    g.python_trusted = False
    g.recalc()
    assert hint(g, "=dou").candidates == ()


# -- sheets --


@pytest.fixture
def sg(g):
    g.add_sheet("Data")
    g.add_sheet("My Sheet")
    g.add_sheet("Bob's")
    return g


def test_a_sheet_is_a_candidate_ending_in_a_bang(sg):
    data = next(c for c in hint(sg, "=Da").candidates if c.name == "Data")
    assert (data.kind, data.insert) == ("sheet", "Data!")
    assert complete(sg, "=Data")[0] == "=Data!"


def test_a_sheet_name_that_needs_quotes_is_quoted(sg):
    assert complete(sg, "=SUM(my")[0] == "=SUM('My Sheet'!"
    assert complete(sg, "=bo")[0] == "='Bob''s'!"


def test_an_open_quote_completes_a_sheet(sg):
    h = hint(sg, "=SUM('my s")
    assert (h.start, [c.insert for c in h.candidates]) == (6, ["My Sheet'!"])
    assert h.call.name == "SUM"
    assert complete(sg, "='Bob''")[0] == "='Bob''s'!"


def test_a_completed_sheet_reference_parses(sg):
    parse(complete(sg, "='My")[0][1:] + "A1")
    parse(complete(sg, "=Bo")[0][1:] + "A1")


def test_a_double_quoted_string_offers_no_sheets(sg):
    assert hint(sg, '="My').candidates == ()


def test_a_quote_after_a_name_is_not_a_sheet(sg):
    assert hint(sg, "=A1'My").candidates == ()


def test_python_mode_offers_no_sheets():
    g = Grid()
    g.add_sheet("Data")
    assert "Data" not in [c.name for c in hint(g, "=Da").candidates]


def test_another_workbooks_table_offers_no_columns(tg):
    assert hint(tg, "=[1]!Sales[").candidates == ()
    assert hint(tg, "=Sheet1!Sales[").candidates == ()
