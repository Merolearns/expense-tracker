"""SQLite storage for the expense tracker.

Two tables, nothing fancy:
  expenses: id, amount, category, note, date
  budgets:   category, amount
"""
import csv
import datetime
import math
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS expenses (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    amount   REAL NOT NULL,
    category TEXT NOT NULL,
    note     TEXT NOT NULL DEFAULT '',
    date     TEXT NOT NULL          -- stored as YYYY-MM-DD
);
CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    amount   REAL NOT NULL
);
"""


def connect(path):
    """Open (and create if needed) the tracker database."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _canonical_category(category):
    # Categories are matched case-insensitively everywhere (totals,
    # budgets, filters), so store one canonical form: "Groceries" logged
    # on Monday and "groceries" on Friday are the same category, but
    # keeping both spellings split the totals and hid the capitalized
    # rows from the budget check entirely.
    return category.strip().lower()


def add_expense(conn, amount, category, note="", date=None):
    """Insert an expense, return its new id."""
    cur = conn.execute(
        "INSERT INTO expenses (amount, category, note, date) VALUES (?, ?, ?, ?)",
        (amount, _canonical_category(category), note, date),
    )
    conn.commit()
    return cur.lastrowid


def list_expenses(conn, month=None, category=None):
    """Return matching expenses, newest first."""
    query = "SELECT id, amount, category, note, date FROM expenses"
    where, params = [], []
    if month:
        where.append("substr(date, 1, 7) = ?")
        params.append(month)
    if category:
        # lower() on both sides so the filter also matches rows stored
        # before categories were canonicalized to lowercase
        where.append("lower(category) = ?")
        params.append(_canonical_category(category))
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY date DESC, id DESC"
    return conn.execute(query, params).fetchall()


def category_totals(conn, month=None):
    """(category, total) pairs for the given month (or all time), biggest first."""
    # group on lower(category) so pre-canonicalization rows stored as
    # "Groceries" merge with "groceries" instead of splitting the total
    query = "SELECT lower(category) AS category, SUM(amount) AS total FROM expenses"
    params = []
    if month:
        query += " WHERE substr(date, 1, 7) = ?"
        params.append(month)
    query += " GROUP BY lower(category) ORDER BY total DESC"
    return [(row["category"], row["total"]) for row in conn.execute(query, params)]


def grand_total(conn, month=None):
    query = "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses"
    params = []
    if month:
        query += " WHERE substr(date, 1, 7) = ?"
        params.append(month)
    return conn.execute(query, params).fetchone()["total"]


def set_budget(conn, category, amount):
    """Create or overwrite the monthly budget for a category."""
    canonical = _canonical_category(category)
    # The primary key is case-sensitive, so the upsert below never fires
    # against a budget stored as "Coffee" before canonicalization --
    # setting "coffee" added a second row and reports showed the
    # category twice, once ok and once OVER. Clear variants first.
    conn.execute(
        "DELETE FROM budgets WHERE lower(trim(category)) = ?", (canonical,)
    )
    conn.execute(
        "INSERT INTO budgets (category, amount) VALUES (?, ?)",
        (canonical, amount),
    )
    conn.commit()


def get_budgets(conn):
    """[(category, amount)] sorted by category."""
    # lower() so a budget stored as "Groceries" before canonicalization
    # still lines up with the lowercase keys category_totals() returns
    rows = conn.execute(
        "SELECT lower(category) AS category, amount FROM budgets ORDER BY category"
    ).fetchall()
    return [(r["category"], r["amount"]) for r in rows]


def _csv_safe(value):
    # Spreadsheet formula injection: a text cell starting with =, +, -
    # or @ (or a tab/CR, which some parsers skip before the trigger
    # char) is run as a formula when the export is opened in Excel or
    # Sheets. Notes and categories are free text, so prefix those cells
    # with a quote to keep them plain text.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_csv(conn, path):
    """Dump all expenses to a CSV file. Returns the number of rows written."""
    rows = conn.execute(
        "SELECT id, amount, category, note, date FROM expenses ORDER BY date, id"
    ).fetchall()
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "amount", "category", "note", "date"])
        writer.writerows(
            [tuple(_csv_safe(v) for v in tuple(r)) for r in rows]
        )
    return len(rows)


def import_csv(conn, path):
    """Load expenses from a CSV file. Returns (imported, skipped).

    Bad rows are counted and skipped rather than aborting the whole file --
    the one time I did it the strict way I lost 40 rows to a single typo.
    """
    imported, skipped = 0, 0
    # utf-8-sig strips a BOM if one is there (Excel saves CSVs with one
    # by default) and reads exactly like utf-8 otherwise -- without it
    # the first header came out as "\ufeffamount" and every row was
    # skipped as a bad row even though the file was fine.
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        # Exports from other tools often write "Amount" or " amount ",
        # and the raw header names made row["amount"] raise KeyError,
        # so every row was skipped as a bad row and a good file
        # imported nothing. Normalize to the lowercase names used below.
        if reader.fieldnames:
            reader.fieldnames = [
                (name or "").strip().lower() for name in reader.fieldnames
            ]
        for row in reader:
            try:
                amount = float(row["amount"])
                category = (row.get("category") or "").strip()
                note = row.get("note") or ""
                date = (row.get("date") or "").strip()
                if not category or not date:
                    raise ValueError("missing category/date")
                # The CLI and the web form both reject zero and negative
                # amounts, but the import path let them through -- a -50 row
                # quietly shrank the month's total. Skip it like any
                # other bad row. float() also parses "nan" and "inf",
                # and nan <= 0 is False, so the <= 0 check alone let
                # those through too -- and one nan row turned every
                # total into $nan.
                if not math.isfinite(amount) or amount <= 0:
                    raise ValueError("amount must be positive")
                # A date like 10/04/2026 or 2026-02-30 used to import fine
                # and then never match any --month filter, so the money
                # silently vanished from every report. Skip it instead.
                # strptime accepts "2026-2-4", but storing it raw broke
                # every --month filter (substr(date, 1, 7) is "2026-2-"),
                # so the row imported fine and then vanished from every
                # report -- store the canonical YYYY-MM-DD form instead,
                # the same form the CLI's date_type already produces.
                date = datetime.datetime.strptime(
                    date, "%Y-%m-%d").date().isoformat()
                add_expense(conn, amount, category, note, date)
                imported += 1
            except (ValueError, KeyError, TypeError):
                skipped += 1
    return imported, skipped


def default_db_path():
    return os.environ.get("EXPENSE_DB", "expenses.db")


def recurring(conn, min_months=3, lookback_months=6):
    """Charges that repeat at the same amount in recent months.

    Returns [(category, amount, n_months)] for (category, amount) pairs
    seen in at least min_months distinct months out of the most recent
    lookback_months calendar months ending at the latest month with any
    expenses. Sorted by amount, largest first. Amounts are compared to
    the cent, so a $12.99 subscription that bumps to $13.99 stops
    matching and stands out instead of hiding inside an average.
    """
    if min_months < 1:
        raise ValueError("min_months must be at least 1")
    if lookback_months < 1:
        raise ValueError("lookback_months must be at least 1")
    months = {
        r["month"]
        for r in conn.execute("SELECT substr(date, 1, 7) AS month FROM expenses")
    }
    if not months:
        return []
    # The window is the last lookback_months calendar months ending at
    # the latest month with expenses. Counting back over months that
    # have expenses used to let a charge from 9 months back count as
    # "last 6 months" whenever the history had a gap, and lookback 0
    # silently meant "all months" (sorted(months)[-0:] is the whole list).
    latest = max(months)
    year, month = int(latest[:4]), int(latest[5:7])
    end = year * 12 + (month - 1)
    recent = {
        f"{(end - back) // 12:04d}-{(end - back) % 12 + 1:02d}"
        for back in range(lookback_months)
    }
    seen = {}
    for row in conn.execute("SELECT category, amount, substr(date, 1, 7) AS month FROM expenses"):
        if row["month"] not in recent:
            continue
        key = (row["category"].strip().lower(), round(row["amount"], 2))
        seen.setdefault(key, set()).add(row["month"])
    return sorted(
        ((cat, amt, len(ms)) for (cat, amt), ms in seen.items() if len(ms) >= min_months),
        key=lambda hit: -hit[1],
    )
