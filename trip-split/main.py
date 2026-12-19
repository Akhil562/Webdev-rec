import json
import os
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation

from flask import Flask, redirect, render_template, request, url_for

app = Flask(__name__)
if os.environ.get("VERCEL"):
    DATABASE_PATH = "/tmp/trip_split.db"
else:
    DATABASE_PATH = os.path.join(app.instance_path, "trip_split.db")


def connect_db():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database():
    os.makedirs(os.path.dirname(DATABASE_PATH), exist_ok=True)
    with closing(connect_db()) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS people (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE
            );
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                paid_by INTEGER NOT NULL REFERENCES people(id),
                split_type TEXT NOT NULL CHECK (split_type IN ('everyone', 'subset')),
                split_people TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settlement_payments (
                id INTEGER PRIMARY KEY,
                from_person_id INTEGER NOT NULL REFERENCES people(id),
                to_person_id INTEGER NOT NULL REFERENCES people(id),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                CHECK (from_person_id != to_person_id)
            );
            """
        )


def get_trip_summary():
    with closing(connect_db()) as connection:
        people_rows = connection.execute(
            "SELECT id, name FROM people ORDER BY id"
        ).fetchall()
        expense_rows = connection.execute(
            """
            SELECT expenses.id, expenses.description, expenses.amount_cents,
                   expenses.paid_by, expenses.split_type, expenses.split_people,
                   people.name AS payer_name
            FROM expenses
            JOIN people ON people.id = expenses.paid_by
            ORDER BY expenses.id DESC
            """
        ).fetchall()
        payment_rows = connection.execute(
            """
            SELECT from_person_id, to_person_id, amount_cents
            FROM settlement_payments
            """
        ).fetchall()

    people = [dict(person) for person in people_rows]
    for person in people:
        person["can_delete"] = True
    people_by_id = {person["id"]: person for person in people}
    person_totals = {
        person["id"]: {
            "paid_cents": 0,
            "share_cents": 0,
            "sent_cents": 0,
            "received_cents": 0,
        }
        for person in people
    }
    expenses = []
    for row in expense_rows:
        expense = dict(row)
        split_ids = json.loads(expense.pop("split_people"))
        base_share, extra_cents = divmod(expense["amount_cents"], len(split_ids))
        expense["split_names"] = []
        expenses.append(expense)
        person_totals[expense["paid_by"]]["paid_cents"] += expense["amount_cents"]
        people_by_id[expense["paid_by"]]["can_delete"] = False
        for index, person_id in enumerate(split_ids):
            share_cents = base_share + (index < extra_cents)
            person_totals[person_id]["share_cents"] += share_cents
            people_by_id[person_id]["can_delete"] = False
            expense["split_names"].append(people_by_id[person_id]["name"])

    for payment in payment_rows:
        person_totals[payment["from_person_id"]]["sent_cents"] += payment["amount_cents"]
        person_totals[payment["to_person_id"]]["received_cents"] += payment["amount_cents"]
        people_by_id[payment["from_person_id"]]["can_delete"] = False
        people_by_id[payment["to_person_id"]]["can_delete"] = False

    balances = []
    for person in people:
        totals = person_totals[person["id"]]
        balances.append(
            {
                "id": person["id"],
                "name": person["name"],
                "paid_cents": totals["paid_cents"],
                "share_cents": totals["share_cents"],
                "balance_cents": (
                    totals["paid_cents"]
                    - totals["share_cents"]
                    + totals["sent_cents"]
                    - totals["received_cents"]
                ),
            }
        )

    settlements = calculate_settlements(balances)
    total_cents = sum(expense["amount_cents"] for expense in expenses)
    return {
        "people": people,
        "expenses": expenses,
        "balances": balances,
        "settlements": settlements,
        "total_cents": total_cents,
    }


def get_trip_page(error=None, status=200, notice=None):
    summary = get_trip_summary()
    return render_template(
        "create_trip.html",
        **summary,
        error=error,
        notice=notice,
    ), status


def calculate_settlements(balances):
    debtors = [
        {
            "person_id": person["id"],
            "name": person["name"],
            "remaining": -person["balance_cents"],
        }
        for person in balances
        if person["balance_cents"] < 0
    ]
    creditors = [
        {
            "person_id": person["id"],
            "name": person["name"],
            "remaining": person["balance_cents"],
        }
        for person in balances
        if person["balance_cents"] > 0
    ]
    transfers = []
    debtor_index = 0
    creditor_index = 0

    while debtor_index < len(debtors) and creditor_index < len(creditors):
        debtor = debtors[debtor_index]
        creditor = creditors[creditor_index]
        amount = min(debtor["remaining"], creditor["remaining"])
        transfers.append(
            {
                "from_person_id": debtor["person_id"],
                "to_person_id": creditor["person_id"],
                "from_name": debtor["name"],
                "to_name": creditor["name"],
                "amount_cents": amount,
            }
        )
        debtor["remaining"] -= amount
        creditor["remaining"] -= amount
        if debtor["remaining"] == 0:
            debtor_index += 1
        if creditor["remaining"] == 0:
            creditor_index += 1

    return transfers


def parse_amount_cents(raw_amount):
    try:
        amount = Decimal(raw_amount.strip())
        rounded_amount = amount.quantize(Decimal("0.01"))
    except InvalidOperation as error:
        raise ValueError("Enter a valid amount with no more than two decimal places.") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Amount must be greater than zero.")
    if amount != rounded_amount:
        raise ValueError("Use no more than two decimal places.")
    amount_cents = int(amount * 100)
    if amount_cents > 9223372036854775807:
        raise ValueError("That amount is too large.")
    return amount_cents


initialize_database()

@app.route("/")
def home():
    return render_template("index.html")

@app.route("/create-trip")
def create_trip():
    notice = None
    if request.args.get("settled") == "1":
        notice = "Payment marked as settled."
    elif request.args.get("removed") == "1":
        notice = "Traveler removed from the trip."
    return get_trip_page(notice=notice)


@app.route("/people", methods=["POST"])
def add_person():
    name = request.form.get("name", "").strip()
    if not name:
        return get_trip_page("Enter a traveler’s name.", 400)

    try:
        with closing(connect_db()) as connection:
            with connection:
                connection.execute("INSERT INTO people (name) VALUES (?)", (name,))
    except sqlite3.IntegrityError:
        return get_trip_page("That traveler is already on the list.", 400)

    return redirect(url_for("create_trip"))


@app.route("/people/<int:person_id>/delete", methods=["POST"])
def delete_person(person_id):
    error = None
    status = 400
    with closing(connect_db()) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            person = connection.execute(
                "SELECT id FROM people WHERE id = ?", (person_id,)
            ).fetchone()
            if person is None:
                error = "That traveler is no longer on the trip."
                status = 404
            else:
                has_records = connection.execute(
                    """
                    SELECT EXISTS (SELECT 1 FROM expenses WHERE paid_by = ?)
                        OR EXISTS (
                            SELECT 1 FROM settlement_payments
                            WHERE from_person_id = ? OR to_person_id = ?
                        )
                    """,
                    (person_id, person_id, person_id),
                ).fetchone()[0]
                if not has_records:
                    split_rows = connection.execute(
                        "SELECT split_people FROM expenses"
                    ).fetchall()
                    has_records = any(
                        person_id in json.loads(row["split_people"])
                        for row in split_rows
                    )
                if has_records:
                    error = "This traveler has saved expenses or payments and cannot be removed."
                else:
                    connection.execute("DELETE FROM people WHERE id = ?", (person_id,))

    if error:
        return get_trip_page(error, status)
    return redirect(url_for("create_trip", removed=1))


@app.route("/expenses", methods=["POST"])
def add_expense():
    description = request.form.get("description", "").strip()
    if not description:
        return get_trip_page("Enter what the expense was for.", 400)

    try:
        amount_cents = parse_amount_cents(request.form.get("amount", ""))
    except ValueError as error:
        return get_trip_page(str(error), 400)
    try:
        payer_id = int(request.form.get("paid_by", ""))
    except (ValueError, TypeError):
        return get_trip_page("Choose who paid and enter a valid amount.", 400)

    split_type = request.form.get("split_type", "")
    with closing(connect_db()) as connection:
        people = connection.execute(
            "SELECT id FROM people ORDER BY id"
        ).fetchall()
        people_ids = [person["id"] for person in people]
        if payer_id not in people_ids:
            return get_trip_page("Choose a traveler who is on the list.", 400)

        if split_type == "everyone":
            split_ids = people_ids
        elif split_type == "subset":
            try:
                submitted_ids = [int(value) for value in request.form.getlist("split_between")]
            except ValueError:
                return get_trip_page("Choose valid travelers for this split.", 400)
            if not submitted_ids or any(person_id not in people_ids for person_id in submitted_ids):
                return get_trip_page("Choose at least one traveler for this split.", 400)
            split_ids = sorted(set(submitted_ids))
        else:
            return get_trip_page("Choose how to split this expense.", 400)

        with connection:
            connection.execute(
                """
                INSERT INTO expenses
                    (description, amount_cents, paid_by, split_type, split_people)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    description,
                    amount_cents,
                    payer_id,
                    split_type,
                    json.dumps(split_ids),
                ),
            )

    return redirect(url_for("create_trip"))


@app.route("/settlements", methods=["POST"])
def mark_settlement_paid():
    try:
        from_person_id = int(request.form.get("from_person_id", ""))
        to_person_id = int(request.form.get("to_person_id", ""))
        amount_cents = int(request.form.get("amount_cents", ""))
    except ValueError:
        return get_trip_page("Could not verify that payment. Please try again.", 400)

    transfer = next(
        (
            item
            for item in get_trip_summary()["settlements"]
            if item["from_person_id"] == from_person_id
            and item["to_person_id"] == to_person_id
            and item["amount_cents"] == amount_cents
        ),
        None,
    )
    if transfer is None:
        return get_trip_page(
            "That suggested payment has changed. Review the current balances and try again.",
            400,
        )

    with closing(connect_db()) as connection:
        with connection:
            connection.execute(
                """
                INSERT INTO settlement_payments
                    (from_person_id, to_person_id, amount_cents)
                VALUES (?, ?, ?)
                """,
                (from_person_id, to_person_id, amount_cents),
            )

    return redirect(url_for("create_trip", settled=1))

if __name__ == "__main__":
    app.run(debug=True)
