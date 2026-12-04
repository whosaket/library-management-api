from datetime import date, datetime, timedelta
from decimal import Decimal
import textwrap

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
import mysql.connector

from db import get_connection

app = Flask(__name__)
CORS(app)

# ---------------------------------------------------------------------------
# Table definitions: primary key + the columns a client is allowed to set.
# Table and column names come from this dict only, never from user input.
# ---------------------------------------------------------------------------
TABLES = {
    "category": {"pk": "cat_id", "cols": ["cname"]},
    "publisher": {"pk": "pub_id", "cols": ["pname"]},
    "members": {
        "pk": "member_id",
        "cols": ["member_name", "email", "phone_no", "doj", "status"],
    },
    "books": {
        "pk": "book_id",
        "cols": ["title", "author", "category_id", "publisher_id", "publication_year"],
    },
    "issue": {
        "pk": "transaction_id",
        "cols": ["book_id", "member_id", "issue_date", "due_date", "return_date", "status"],
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _safe(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):  # SUM()/AVG() return Decimal in MySQL
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def to_json_safe(rows):
    """Convert date/datetime/Decimal values so jsonify can handle them."""
    return [{k: _safe(v) for k, v in row.items()} for row in rows]


def run_query(sql, params=(), one=False):
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    rows = to_json_safe(rows)
    return (rows[0] if rows else None) if one else rows


def run_write(sql, params=()):
    """Run an INSERT/UPDATE/DELETE. Returns (rowcount, lastrowid)."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        conn.commit()
        result = (cur.rowcount, cur.lastrowid)
        cur.close()
    finally:
        conn.close()
    return result


def next_id(table):
    pk = TABLES[table]["pk"]
    row = run_query(f"SELECT COALESCE(MAX({pk}), 0) + 1 AS n FROM {table}", one=True)
    return row["n"]


@app.errorhandler(mysql.connector.Error)
def handle_db_error(err):
    # 1451/1452 = foreign key violations, 1062 = duplicate key
    code = getattr(err, "errno", None)
    if code in (1451, 1452):
        return jsonify({"error": "Foreign key constraint failed", "detail": str(err)}), 409
    if code == 1062:
        return jsonify({"error": "Duplicate entry", "detail": str(err)}), 409
    return jsonify({"error": "Database error", "detail": str(err)}), 500


@app.errorhandler(Exception)
def handle_any_error(err):
    # Always answer with JSON so the web page can show the real reason.
    from werkzeug.exceptions import HTTPException
    if isinstance(err, HTTPException):
        return jsonify({"error": err.description}), err.code
    app.logger.exception(err)
    return jsonify({"error": "Server error", "detail": str(err)}), 500


# ---------------------------------------------------------------------------
# Generic CRUD routes for all 5 tables
# ---------------------------------------------------------------------------
def register_crud(table):
    pk = TABLES[table]["pk"]
    cols = TABLES[table]["cols"]

    def list_all():
        return jsonify(run_query(f"SELECT * FROM {table}"))

    def get_one(item_id):
        row = run_query(f"SELECT * FROM {table} WHERE {pk} = %s", (item_id,), one=True)
        if row is None:
            return jsonify({"error": f"{table} id {item_id} not found"}), 404
        return jsonify(row)

    def create():
        data = request.get_json(silent=True) or {}
        new_id = data.get(pk) or next_id(table)
        fields = [pk] + [c for c in cols if c in data]
        values = [new_id] + [data[c] for c in cols if c in data]
        sql = f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join(['%s'] * len(fields))})"
        run_write(sql, values)
        return jsonify({pk: new_id}), 201

    def update(item_id):
        data = request.get_json(silent=True) or {}
        fields = [c for c in cols if c in data]
        if not fields:
            return jsonify({"error": "No valid fields to update", "allowed": cols}), 400
        sql = f"UPDATE {table} SET {', '.join(f + ' = %s' for f in fields)} WHERE {pk} = %s"
        run_write(sql, [data[f] for f in fields] + [item_id])
        row = run_query(f"SELECT * FROM {table} WHERE {pk} = %s", (item_id,), one=True)
        if row is None:
            return jsonify({"error": f"{table} id {item_id} not found"}), 404
        return jsonify(row)

    def delete(item_id):
        count, _ = run_write(f"DELETE FROM {table} WHERE {pk} = %s", (item_id,))
        if count == 0:
            return jsonify({"error": f"{table} id {item_id} not found"}), 404
        return jsonify({"deleted": item_id})

    base = f"/{table}"
    app.add_url_rule(base, f"{table}_list", list_all, methods=["GET"])
    app.add_url_rule(f"{base}/<int:item_id>", f"{table}_get", get_one, methods=["GET"])
    app.add_url_rule(base, f"{table}_create", create, methods=["POST"])
    app.add_url_rule(f"{base}/<int:item_id>", f"{table}_update", update, methods=["PUT"])
    app.add_url_rule(f"{base}/<int:item_id>", f"{table}_delete", delete, methods=["DELETE"])


for _table in TABLES:
    register_crud(_table)


# ---------------------------------------------------------------------------
# Library-specific routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    """Serve the web page (index.html must be in the same folder as app.py)."""
    return send_from_directory(app.root_path, "index.html")


@app.route("/api")
def home():
    return jsonify(
        {
            "message": "Library Management API",
            "tables": list(TABLES.keys()),
            "extra_routes": [
                "GET /books/details",
                "GET /books/search?q=<text>",
                "GET /members/<id>/issues",
                "GET /issue/overdue",
                "POST /issue/borrow",
                "POST /issue/<transaction_id>/return",
                "GET /dashboard/queries",
                "GET /dashboard/summary",
                "GET /dashboard/run/<query_id>?period=all|this|last|YYYY-MM",
            ],
        }
    )


@app.route("/books/details", methods=["GET"])
def books_with_details():
    """Books joined with category and publisher names."""
    sql = """
        SELECT b.book_id, b.title, b.author, b.publication_year,
               c.cname AS category, p.pname AS publisher
        FROM books b
        LEFT JOIN category c ON b.category_id = c.cat_id
        LEFT JOIN publisher p ON b.publisher_id = p.pub_id
        ORDER BY b.book_id
    """
    return jsonify(run_query(sql))


@app.route("/books/search", methods=["GET"])
def search_books():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Provide a search term, e.g. /books/search?q=python"}), 400
    like = f"%{q}%"
    rows = run_query(
        "SELECT * FROM books WHERE title LIKE %s OR author LIKE %s", (like, like)
    )
    return jsonify(rows)


@app.route("/members/<int:member_id>/issues", methods=["GET"])
def member_issues(member_id):
    sql = """
        SELECT i.transaction_id, b.title, i.issue_date, i.due_date,
               i.return_date, i.status
        FROM issue i
        JOIN books b ON i.book_id = b.book_id
        WHERE i.member_id = %s
        ORDER BY i.issue_date DESC
    """
    return jsonify(run_query(sql, (member_id,)))


@app.route("/issue/overdue", methods=["GET"])
def overdue():
    """Books not yet returned and past their due date."""
    sql = """
        SELECT i.transaction_id, b.title, m.member_name, i.issue_date, i.due_date
        FROM issue i
        JOIN books b ON i.book_id = b.book_id
        JOIN members m ON i.member_id = m.member_id
        WHERE i.return_date IS NULL AND i.due_date < CURDATE()
        ORDER BY i.due_date
    """
    return jsonify(run_query(sql))


@app.route("/issue/borrow", methods=["POST"])
def borrow_book():
    """Body: {"book_id": 1, "member_id": 2, "days": 14}  (days is optional)."""
    data = request.get_json(silent=True) or {}
    if "book_id" not in data or "member_id" not in data:
        return jsonify({"error": "book_id and member_id are required"}), 400

    book_id, member_id = data["book_id"], data["member_id"]
    days = int(data.get("days", 14))

    if run_query("SELECT 1 FROM books WHERE book_id = %s", (book_id,), one=True) is None:
        return jsonify({"error": "Book not found"}), 404
    if run_query("SELECT 1 FROM members WHERE member_id = %s", (member_id,), one=True) is None:
        return jsonify({"error": "Member not found"}), 404

    already = run_query(
        "SELECT transaction_id FROM issue WHERE book_id = %s AND return_date IS NULL",
        (book_id,),
        one=True,
    )
    if already:
        return jsonify({"error": "Book is already issued", "transaction_id": already["transaction_id"]}), 409

    today = date.today()
    due = today + timedelta(days=days)
    tid = next_id("issue")
    run_write(
        "INSERT INTO issue (transaction_id, book_id, member_id, issue_date, due_date, return_date, status) "
        "VALUES (%s, %s, %s, %s, %s, NULL, %s)",
        (tid, book_id, member_id, today, due, "Issued"),
    )
    return jsonify({"transaction_id": tid, "issue_date": today.isoformat(), "due_date": due.isoformat()}), 201


@app.route("/issue/<int:transaction_id>/return", methods=["POST"])
def return_book(transaction_id):
    row = run_query(
        "SELECT return_date FROM issue WHERE transaction_id = %s", (transaction_id,), one=True
    )
    if row is None:
        return jsonify({"error": "Transaction not found"}), 404
    if row["return_date"] is not None:
        return jsonify({"error": "Book already returned"}), 409

    today = date.today()
    run_write(
        "UPDATE issue SET return_date = %s, status = %s WHERE transaction_id = %s",
        (today, "Returned", transaction_id),
    )
    return jsonify({"transaction_id": transaction_id, "return_date": today.isoformat()})


# ---------------------------------------------------------------------------
# Dashboard: a fixed menu of SQL queries chosen from a dropdown.
# The client only sends a query *id* (and a period); the SQL text below is the
# only SQL that ever runs, and the period is passed as bound parameters.
# ---------------------------------------------------------------------------
# "uses_period": True  -> the query is filtered by the selected issue-date period
#   (the SQL must contain exactly two %s: period start, period end (exclusive)).
# "chart": (label_column, value_column) -> drawn as a bar chart next to the table.
DASHBOARD_QUERIES = {
    "total_issued": {
        "label": "Number of books issued",
        "description": "How many loans were made in the period, and how many are still out.",
        "uses_period": True,
        "sql": """
            SELECT COUNT(*) AS books_issued,
                   COALESCE(SUM(i.return_date IS NOT NULL), 0) AS returned,
                   COALESCE(SUM(i.return_date IS NULL), 0) AS not_returned
            FROM issue i
            WHERE i.issue_date >= %s AND i.issue_date < %s
        """,
    },
    "top_authors": {
        "label": "Most borrowed authors",
        "description": "Authors ranked by how many times their books were issued.",
        "uses_period": True,
        "chart": ("author", "times_issued"),
        "sql": """
            SELECT b.author, COUNT(*) AS times_issued
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            WHERE i.issue_date >= %s AND i.issue_date < %s
            GROUP BY b.author
            ORDER BY times_issued DESC, b.author
        """,
    },
    "top_books": {
        "label": "Most borrowed books",
        "description": "Book titles ranked by number of times issued.",
        "uses_period": True,
        "chart": ("title", "times_issued"),
        "sql": """
            SELECT b.title, b.author, COUNT(*) AS times_issued
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            WHERE i.issue_date >= %s AND i.issue_date < %s
            GROUP BY b.book_id, b.title, b.author
            ORDER BY times_issued DESC, b.title
        """,
    },
    "by_category": {
        "label": "Issues by category",
        "description": "Which categories are borrowed the most.",
        "uses_period": True,
        "chart": ("category", "times_issued"),
        "sql": """
            SELECT c.cname AS category, COUNT(*) AS times_issued
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            JOIN category c ON b.category_id = c.cat_id
            WHERE i.issue_date >= %s AND i.issue_date < %s
            GROUP BY c.cat_id, c.cname
            ORDER BY times_issued DESC, c.cname
        """,
    },
    "by_publisher": {
        "label": "Issues by publisher",
        "description": "Which publishers' books are borrowed the most.",
        "uses_period": True,
        "chart": ("publisher", "times_issued"),
        "sql": """
            SELECT p.pname AS publisher, COUNT(*) AS times_issued
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            JOIN publisher p ON b.publisher_id = p.pub_id
            WHERE i.issue_date >= %s AND i.issue_date < %s
            GROUP BY p.pub_id, p.pname
            ORDER BY times_issued DESC, p.pname
        """,
    },
    "top_members": {
        "label": "Most active members",
        "description": "Members ranked by number of books borrowed.",
        "uses_period": True,
        "chart": ("member_name", "books_borrowed"),
        "sql": """
            SELECT m.member_name, COUNT(*) AS books_borrowed
            FROM issue i
            JOIN members m ON i.member_id = m.member_id
            WHERE i.issue_date >= %s AND i.issue_date < %s
            GROUP BY m.member_id, m.member_name
            ORDER BY books_borrowed DESC, m.member_name
        """,
    },
    "monthly_trend": {
        "label": "Books issued per month",
        "description": "Monthly loan counts across all time (ignores the period filter).",
        "uses_period": False,
        "chart": ("month", "books_issued"),
        "sql": """
            SELECT CONCAT(YEAR(issue_date), '-', LPAD(MONTH(issue_date), 2, '0')) AS month, COUNT(*) AS books_issued
            FROM issue
            GROUP BY YEAR(issue_date), MONTH(issue_date)
            ORDER BY YEAR(issue_date), MONTH(issue_date)
        """,
    },
    "currently_issued": {
        "label": "Books currently issued (not returned)",
        "description": "Every loan that has no return date yet (ignores the period filter).",
        "uses_period": False,
        "sql": """
            SELECT i.transaction_id, b.title, m.member_name, i.issue_date, i.due_date,
                   GREATEST(DATEDIFF(CURDATE(), i.due_date), 0) AS days_overdue
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            JOIN members m ON i.member_id = m.member_id
            WHERE i.return_date IS NULL
            ORDER BY i.due_date
        """,
    },
    "overdue": {
        "label": "Overdue books with days late",
        "description": "Not returned and past the due date, as of today (ignores the period filter).",
        "uses_period": False,
        "chart": ("title", "days_overdue"),
        "sql": """
            SELECT b.title, m.member_name, i.due_date,
                   DATEDIFF(CURDATE(), i.due_date) AS days_overdue
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            JOIN members m ON i.member_id = m.member_id
            WHERE i.return_date IS NULL AND i.due_date < CURDATE()
            ORDER BY days_overdue DESC
        """,
    },
    "late_returns": {
        "label": "Books returned late",
        "description": "Returned after the due date, with how many days late.",
        "uses_period": True,
        "sql": """
            SELECT i.transaction_id, b.title, m.member_name, i.due_date, i.return_date,
                   DATEDIFF(i.return_date, i.due_date) AS days_late
            FROM issue i
            JOIN books b ON i.book_id = b.book_id
            JOIN members m ON i.member_id = m.member_id
            WHERE i.return_date IS NOT NULL AND i.return_date > i.due_date
              AND i.issue_date >= %s AND i.issue_date < %s
            ORDER BY days_late DESC
        """,
    },
    "never_borrowed": {
        "label": "Books never borrowed",
        "description": "Titles with no loan record at all (ignores the period filter).",
        "uses_period": False,
        "sql": """
            SELECT b.book_id, b.title, b.author
            FROM books b
            LEFT JOIN issue i ON b.book_id = i.book_id
            WHERE i.transaction_id IS NULL
            ORDER BY b.book_id
        """,
    },
    "inactive_borrowers": {
        "label": "Members who never borrowed",
        "description": "Members with no loan record (ignores the period filter).",
        "uses_period": False,
        "sql": """
            SELECT m.member_id, m.member_name, m.email, m.status
            FROM members m
            LEFT JOIN issue i ON m.member_id = i.member_id
            WHERE i.transaction_id IS NULL
            ORDER BY m.member_id
        """,
    },
    "books_per_category": {
        "label": "Number of books per category",
        "description": "Catalogue size by category (ignores the period filter).",
        "uses_period": False,
        "chart": ("category", "total_books"),
        "sql": """
            SELECT c.cname AS category, COUNT(b.book_id) AS total_books
            FROM category c
            LEFT JOIN books b ON b.category_id = c.cat_id
            GROUP BY c.cat_id, c.cname
            ORDER BY total_books DESC, c.cname
        """,
    },
}


def resolve_period(period):
    """Turn 'all' / 'this' / 'last' / 'YYYY-MM' into (start, end_exclusive, label)."""
    today = date.today()
    this_start = today.replace(day=1)
    if period == "all":
        return date(1900, 1, 1), date(9999, 12, 31), "All time"
    if period == "this":
        start = this_start
    elif period == "last":
        start = (this_start - timedelta(days=1)).replace(day=1)
    else:
        try:
            start = datetime.strptime(period, "%Y-%m").date()
        except ValueError:
            return None
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)  # first day of next month
    return start, end, start.strftime("%B %Y")


@app.route("/dashboard/queries", methods=["GET"])
def dashboard_queries():
    return jsonify(
        [
            {"id": k, "label": v["label"], "description": v["description"], "uses_period": v["uses_period"]}
            for k, v in DASHBOARD_QUERIES.items()
        ]
    )


@app.route("/dashboard/summary", methods=["GET"])
def dashboard_summary():
    """Headline numbers for the cards at the top of the dashboard."""
    row = run_query(
        """
        SELECT (SELECT COUNT(*) FROM books) AS total_books,
               (SELECT COUNT(*) FROM members WHERE status = 'Active') AS active_members,
               (SELECT COUNT(*) FROM issue WHERE return_date IS NULL) AS books_out,
               (SELECT COUNT(*) FROM issue WHERE return_date IS NULL AND due_date < CURDATE()) AS overdue,
               (SELECT CONCAT(YEAR(MAX(issue_date)), '-', LPAD(MONTH(MAX(issue_date)), 2, '0')) FROM issue) AS latest_issue_month
        """,
        one=True,
    )
    return jsonify(row)


@app.route("/dashboard/run/<query_id>", methods=["GET"])
def dashboard_run(query_id):
    q = DASHBOARD_QUERIES.get(query_id)
    if q is None:
        return jsonify({"error": "Unknown query"}), 404

    params, period_label = (), None
    if q["uses_period"]:
        resolved = resolve_period(request.args.get("period", "all"))
        if resolved is None:
            return jsonify({"error": "period must be all, this, last or YYYY-MM"}), 400
        start, end, period_label = resolved
        params = (start, end)

    rows = run_query(q["sql"], params)
    return jsonify(
        {
            "id": query_id,
            "label": q["label"],
            "description": q["description"],
            "period": period_label,
            "chart": list(q["chart"]) if "chart" in q else None,
            "sql": textwrap.dedent(q["sql"]).strip(),
            "columns": list(rows[0].keys()) if rows else [],
            "rows": rows,
        }
    )


if __name__ == "__main__":
    app.run(debug=True)
