"""Tests for the report math. Uses a throwaway in-memory database."""
import pytest

import db
import reports


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def seed(conn):
    db.add_expense(conn, 40.0, "groceries", "weekly run", "2026-10-03")
    db.add_expense(conn, 60.0, "groceries", "costco", "2026-10-15")
    db.add_expense(conn, 25.0, "coffee", "", "2026-10-20")
    db.add_expense(conn, 100.0, "groceries", "old", "2026-09-01")  # different month


def test_category_totals_group_and_sum(conn):
    seed(conn)
    totals = dict(db.category_totals(conn, month="2026-10"))
    assert totals == {"groceries": 100.0, "coffee": 25.0}


def test_totals_respect_month_filter(conn):
    seed(conn)
    totals = dict(db.category_totals(conn, month="2026-09"))
    assert totals == {"groceries": 100.0}


def test_grand_total(conn):
    seed(conn)
    assert db.grand_total(conn, month="2026-10") == 125.0
    assert db.grand_total(conn, month="2026-11") == 0.0


def test_summary_text_lists_categories_and_grand_total(conn):
    seed(conn)
    text = reports.summary(conn, "2026-10")
    assert "groceries" in text and "coffee" in text
    assert "$125.00" in text


def test_summary_empty_month(conn):
    assert "No expenses recorded." in reports.summary(conn, "2026-11")


def test_budget_status_thresholds():
    assert reports.budget_status(50, 100) == "ok"
    assert reports.budget_status(80, 100) == "WARNING"
    assert reports.budget_status(99, 100) == "WARNING"
    assert reports.budget_status(100, 100) == "OVER"
    assert reports.budget_status(150, 100) == "OVER"


def test_budget_check_flags_warning_and_over(conn):
    db.add_expense(conn, 85.0, "coffee", "", "2026-10-05")
    db.add_expense(conn, 210.0, "groceries", "", "2026-10-06")
    db.set_budget(conn, "coffee", 100.0)
    db.set_budget(conn, "groceries", 200.0)
    db.set_budget(conn, "rent", 1500.0)  # no spending this month
    text = reports.budget_check(conn, "2026-10")
    assert "WARNING" in text   # coffee at 85%
    assert "OVER" in text       # groceries at 105%
    assert "rent" in text       # budgeted but unspent still listed


def test_budget_check_without_budgets(conn):
    assert "No budgets set." in reports.budget_check(conn, "2026-10")


def test_table_columns_line_up():
    lines = reports.format_table(["name", "spent"], [["groceries", "$42.18"], ["coffee", "$9.99"]])
    # separator matches the header width
    assert lines[1] == "-" * len(lines[0])
    # the value column starts at the same offset in the header and every row
    assert lines[0].index("spent") == lines[2].index("$") == lines[3].index("$")


def test_import_skips_bad_rows(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    csv_file.write_text(
        "id,amount,category,note,date\n"
        "1,12.5,groceries,ok,2026-10-01\n"
        "2,notanumber,coffee,bad amount,2026-10-02\n"
        "3,9.99,,missing category,2026-10-03\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (1, 2)
    assert db.grand_total(conn) == 12.5


def test_import_skips_non_finite_amounts(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    csv_file.write_text(
        "id,amount,category,note,date\n"
        "1,12.5,groceries,ok,2026-10-01\n"
        # float() parses nan/inf and nan <= 0 is False, so the old
        # guard let these through and one nan row poisoned every total
        "2,nan,groceries,broken,2026-10-02\n"
        "3,inf,coffee,broken,2026-10-03\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (1, 2)
    assert db.grand_total(conn) == 12.5


def test_import_skips_bad_dates(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    csv_file.write_text(
        "id,amount,category,note,date\n"
        "1,12.5,groceries,ok,2026-10-01\n"
        # US-style date: imports fine but never matches any --month filter,
        # so the money silently vanished from every report
        "2,9.99,coffee,us date,10/04/2026\n"
        # impossible date
        "3,5.0,coffee,feb 30,2026-02-30\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (1, 2)
    assert db.grand_total(conn) == 12.5


def test_import_normalizes_non_padded_dates(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    csv_file.write_text(
        "id,amount,category,note,date\n"
        "1,12.5,groceries,ok,2026-2-4\n"
    )
    # strptime accepts "2026-2-4", but the raw string used to be stored
    # as-is, so substr(date, 1, 7) came out "2026-2-" and the row never
    # matched any --month filter -- the money silently vanished from
    # every report even though the import reported success
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (1, 0)
    rows = db.list_expenses(conn, month="2026-02")
    assert len(rows) == 1
    assert rows[0]["date"] == "2026-02-04"
    assert db.grand_total(conn, "2026-02") == 12.5


def test_import_skips_non_positive_amounts(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    csv_file.write_text(
        "id,amount,category,note,date\n"
        "1,12.5,groceries,ok,2026-10-01\n"
        # a negative row would quietly shrink the month's total, and a
        # zero row is not an expense at all -- same as the CLI, skip them
        "2,-50.0,groceries,refund?,2026-10-02\n"
        "3,0,coffee,free sample,2026-10-03\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (1, 2)
    assert db.grand_total(conn) == 12.5


def seed_recurring(conn):
    for month in ("2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"):
        db.add_expense(conn, 1450.0, "rent", "", f"{month}-01")
    for month in ("2026-08", "2026-09", "2026-10"):
        db.add_expense(conn, 15.99, "subscriptions", "streamer", f"{month}-15")
    db.add_expense(conn, 1450.0, "rent", "", "2026-01-01")  # outside lookback
    db.add_expense(conn, 42.0, "groceries", "one-off", "2026-10-03")


def test_recurring_finds_repeated_charges(conn):
    seed_recurring(conn)
    hits = db.recurring(conn)
    assert ("rent", 1450.0, 6) in hits
    assert ("subscriptions", 15.99, 3) in hits
    assert all(hit[0] != "groceries" for hit in hits)


def test_recurring_needs_min_months(conn):
    seed_recurring(conn)
    hits = db.recurring(conn, min_months=4)
    assert len(hits) == 1 and hits[0][0] == "rent"


def test_recurring_report_lists_charges(conn):
    seed_recurring(conn)
    text = reports.recurring(conn)
    assert "rent" in text and "$1,450.00" in text
    assert "subscriptions" in text and "$15.99" in text


def test_recurring_report_quiet_when_nothing(conn):
    seed(conn)
    assert "Nothing repeated" in reports.recurring(conn)


def test_import_handles_excel_bom(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    # Excel saves CSVs with a UTF-8 BOM by default; the BOM used to make
    # DictReader see the first header as "\ufeffamount", so every row
    # was skipped as a bad row and a good file imported nothing.
    csv_file.write_bytes(
        b"\xef\xbb\xbf"
        b"amount,category,note,date\n"
        b"12.5,groceries,ok,2026-10-01\n"
        b"9.99,coffee,ok,2026-10-02\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (2, 0)
    assert db.grand_total(conn) == pytest.approx(22.49)


def test_import_handles_capitalized_headers(conn, tmp_path):
    csv_file = tmp_path / "expenses.csv"
    # exports from other tools write "Amount" or " Category " -- the
    # raw header names made row["amount"] raise KeyError, so every
    # row was skipped as a bad row and a good file imported nothing
    csv_file.write_text(
        "Amount, Category ,Note,DATE\n"
        "12.5,groceries,ok,2026-10-01\n"
        "9.99,coffee,ok,2026-10-02\n"
    )
    imported, skipped = db.import_csv(conn, str(csv_file))
    assert (imported, skipped) == (2, 0)
    assert db.grand_total(conn) == pytest.approx(22.49)


def test_recurring_ignores_months_outside_the_calendar_window(conn):
    # a gap in the history used to let a charge from 9 months back count
    # as "last 6 months", because only months with expenses were counted
    for month in ("2026-08", "2026-09", "2026-10"):
        db.add_expense(conn, 1450.0, "rent", "", f"{month}-01")
    db.add_expense(conn, 1450.0, "rent", "", "2026-01-01")
    hits = db.recurring(conn)
    assert ("rent", 1450.0, 3) in hits


def test_recurring_rejects_non_positive_window(conn):
    seed_recurring(conn)
    with pytest.raises(ValueError, match="min_months must be at least 1"):
        db.recurring(conn, min_months=0)
    with pytest.raises(ValueError, match="lookback_months must be at least 1"):
        db.recurring(conn, lookback_months=0)


def test_category_case_is_canonicalized(conn):
    # "Groceries" and "groceries" used to be two categories: the totals
    # split, and the capitalized rows were invisible to the budget check
    # (a $40 Groceries run never counted against the groceries budget).
    db.add_expense(conn, 40.0, "Groceries", "weekly run", "2026-10-03")
    db.add_expense(conn, 60.0, "groceries", "costco", "2026-10-15")
    db.add_expense(conn, 5.0, " GROCERIES ", "snacks", "2026-10-20")
    assert dict(db.category_totals(conn, month="2026-10")) == {"groceries": 105.0}
    db.set_budget(conn, "Groceries", 80.0)
    text = reports.budget_check(conn, "2026-10")
    assert "$105.00" in text and "OVER" in text


def test_category_filter_ignores_case(conn):
    seed(conn)
    assert len(db.list_expenses(conn, category="GROCERIES")) == 3
    assert len(db.list_expenses(conn, category="Groceries")) == 3


def test_totals_merge_pre_canonicalization_rows(conn):
    # rows stored before categories were lowercased keep their spelling
    # in the table; totals and budgets must still merge them
    conn.execute(
        "INSERT INTO expenses (amount, category, note, date) VALUES (?, ?, ?, ?)",
        (30.0, "Coffee", "beans", "2026-10-02"),
    )
    conn.execute(
        "INSERT INTO expenses (amount, category, note, date) VALUES (?, ?, ?, ?)",
        (10.0, "coffee", "cup", "2026-10-09"),
    )
    conn.execute(
        "INSERT INTO budgets (category, amount) VALUES (?, ?)", ("Coffee", 35.0)
    )
    conn.commit()
    assert dict(db.category_totals(conn, month="2026-10")) == {"coffee": 40.0}
    assert db.get_budgets(conn) == [("coffee", 35.0)]
    assert len(db.list_expenses(conn, category="coffee")) == 2


def test_resetting_budget_replaces_pre_canonicalization_row(conn):
    # the budgets primary key is case-sensitive, so re-setting "coffee"
    # used to insert a second row next to the legacy "Coffee" one and
    # the report showed the category twice with opposite verdicts
    conn.execute(
        "INSERT INTO budgets (category, amount) VALUES (?, ?)", ("Coffee", 80.0)
    )
    conn.commit()
    db.add_expense(conn, 60.0, "coffee", "beans", "2026-10-03")
    db.set_budget(conn, "coffee", 50.0)
    assert db.get_budgets(conn) == [("coffee", 50.0)]
    text = reports.budget_check(conn, "2026-10")
    assert text.count("coffee") == 1 and "OVER" in text


def test_export_csv_neutralizes_formula_cells(conn, tmp_path):
    # a note/category starting with =, +, - or @ is executed as a
    # formula when the export is opened in a spreadsheet -- the export
    # prefixes those cells so they stay plain text
    import csv as csv_mod

    db.add_expense(conn, 5.0, "@misc", "=2+5", "2026-10-03")
    db.add_expense(conn, 5.0, "food", "normal note", "2026-10-04")
    path = tmp_path / "out.csv"
    assert db.export_csv(conn, str(path)) == 2
    with open(path, newline="") as f:
        rows = list(csv_mod.DictReader(f))
    assert rows[0]["category"] == "'@misc"
    assert rows[0]["note"] == "'=2+5"
    assert rows[1]["category"] == "food"
    assert rows[1]["note"] == "normal note"
