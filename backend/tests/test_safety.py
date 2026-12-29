import time

import pytest

from app.models import Base
from app.safety import UnknownNameError, UnsafeQueryError, validate_read_query

TABLES = {table.name: [column.name for column in table.columns] for table in Base.metadata.sorted_tables}


@pytest.mark.parametrize("sql", [
    "SELECT name FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
    "WITH totals AS (SELECT customer_id, SUM(total_amount) AS spend FROM orders GROUP BY 1) SELECT * FROM totals",
    "SELECT to_char(date_trunc('month', order_date), 'YYYY-MM') AS month, COUNT(*) FROM orders GROUP BY 1",
    "SELECT DATE(order_date), EXTRACT(YEAR FROM order_date), order_date::date FROM orders",
    "SELECT name, RANK() OVER (ORDER BY unit_price DESC) FROM products",
    "SELECT d::date FROM generate_series('2025-01-01'::date, '2025-12-01'::date, INTERVAL '1 month') AS d",
    "SELECT COUNT(*) FILTER (WHERE status = 'cancelled'), ROUND(AVG(total_amount), 2) FROM orders",
    "SELECT country FROM customers UNION SELECT category FROM products",
    "SELECT status, COUNT(*) FROM orders GROUP BY ROLLUP (status)",
    "SELECT EXTRACT(month FROM order_date), DATE_PART('month', order_date), INTERVAL '1' month FROM orders",
    "SELECT total_amount::numeric(10, 2), id::text, '1 day'::interval, order_date::timestamp FROM orders",
])
def test_accepts_common_analytics_sql(sql):
    validate_read_query(sql, TABLES, 100)


def test_keeps_a_smaller_limit():
    sql = validate_read_query("SELECT name FROM products ORDER BY unit_price DESC LIMIT 5", TABLES, 101)
    assert sql.endswith("LIMIT 5")


def test_caps_a_larger_limit():
    assert validate_read_query("SELECT name FROM products LIMIT 1000", TABLES, 101).endswith("LIMIT 101")


def test_adds_a_limit_when_missing():
    assert validate_read_query("SELECT name FROM products", TABLES, 101).endswith("LIMIT 101")


@pytest.mark.parametrize("sql", [
    "DELETE FROM orders",
    "UPDATE products SET unit_price = 1",
    "DROP TABLE orders",
    "SELECT 1; SELECT 2",
    "",
])
def test_rejects_anything_but_a_single_select(sql):
    with pytest.raises(UnsafeQueryError):
        validate_read_query(sql, TABLES, 100)


def test_rejects_tables_outside_the_exposed_list():
    with pytest.raises(UnsafeQueryError, match="outside the exposed schema"):
        validate_read_query("SELECT * FROM staff", TABLES, 100)


def test_rejects_schema_qualified_tables():
    with pytest.raises(UnsafeQueryError, match="Schema-qualified"):
        validate_read_query("SELECT * FROM public.orders", TABLES, 100)


def test_rejects_functions_outside_the_allowlist():
    with pytest.raises(UnsafeQueryError, match="not allowed"):
        validate_read_query("SELECT md5(name) FROM customers", TABLES, 100)


def test_only_fixable_rejections_are_marked_retryable():
    with pytest.raises(UnsafeQueryError) as write_attempt:
        validate_read_query("DELETE FROM orders", TABLES, 100)
    with pytest.raises(UnsafeQueryError) as unknown_table:
        validate_read_query("SELECT * FROM staff", TABLES, 100)
    assert write_attempt.value.retryable is False and unknown_table.value.retryable is True


@pytest.mark.parametrize("sql", [
    # A CTE named after a hidden table: inside its own body the name is still the real table.
    "WITH users AS (SELECT * FROM users) SELECT * FROM users",
    "WITH pg_class AS (SELECT * FROM pg_class) SELECT relname FROM pg_class",
    "WITH a AS (SELECT 1), users AS (SELECT * FROM users) SELECT * FROM users",
    # A CTE defined inside a subquery is not visible outside it.
    "SELECT id FROM orders WHERE EXISTS (WITH users AS (SELECT 1) SELECT 1) UNION ALL SELECT id FROM users",
    # Quoted names keep their case; unquoted names are folded: "USERS" does not hide users.
    'WITH "USERS" AS (SELECT 1) SELECT * FROM USERS',
    "SELECT * FROM (WITH users AS (SELECT 1) SELECT * FROM orders) o JOIN users u ON true",
])
def test_cte_names_cannot_hide_other_tables(sql):
    with pytest.raises(UnsafeQueryError, match="outside the exposed schema"):
        validate_read_query(sql, TABLES, 100)


@pytest.mark.parametrize("sql", [
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5) SELECT * FROM n",
    "WITH a AS (SELECT * FROM orders), b AS (SELECT * FROM a) SELECT COUNT(*) FROM b",
    'WITH "Totals" AS (SELECT 1 AS x) SELECT * FROM "Totals"',
    "WITH orders AS (SELECT * FROM orders WHERE status = 'paid') SELECT COUNT(*) FROM orders",
])
def test_ctes_that_only_use_allowed_tables_still_work(sql):
    validate_read_query(sql, TABLES, 100)


@pytest.mark.parametrize("comment", [
    "-- x */ , current_setting('server_version') AS v /* \n",
    "-- x */ , (SELECT COUNT(*) FROM pg_catalog.pg_class) AS n /* \n",
])
def test_text_in_a_comment_never_becomes_sql(comment):
    """The checked tree is written back as SQL. A line comment used to come back as /* ... */, which its text could end."""
    assert validate_read_query(f"SELECT id {comment} FROM orders", TABLES, 101) == "SELECT id FROM orders LIMIT 101"


@pytest.mark.parametrize("sql", [
    # sqlglot writes each of these strings back so that it ends early, and the text after it becomes SQL.
    r"SELECT E'a\\' AS a, ' AS x, current_setting(status) AS v FROM orders --' AS b FROM orders",
    "SELECT INTERVAL '1'' AS a, current_setting(status) AS b, ''1' day FROM orders",
    "SELECT DATE_PART('year FROM order_date), current_setting(''a''), EXTRACT(''year', order_date) FROM orders",
])
def test_text_in_a_string_never_becomes_sql(sql):
    with pytest.raises(UnsafeQueryError):
        validate_read_query(sql, TABLES, 100)


def test_what_runs_is_checked_as_it_is_written():
    """The returned SQL passes the checks itself and is not rewritten any further."""
    for sql in ("SELECT DATE_PART('month', order_date) /* x */ FROM orders", "SELECT INTERVAL '1' day, 'a' 'b' FROM orders"):
        written = validate_read_query(sql, TABLES, 100)
        assert validate_read_query(written, TABLES, 100) == written


@pytest.mark.parametrize("sql", ["SELECT 'a FROM orders", "SELECT id FROM orders /* a", 'SELECT "id FROM orders'])
def test_rejects_sql_with_an_open_string_or_comment(sql):
    with pytest.raises(UnsafeQueryError, match="could not be parsed"):
        validate_read_query(sql, TABLES, 100)


LONG = "a" * 63


@pytest.mark.parametrize("sql", [
    # PostgreSQL runs value.name as the function name(value) when value has no field or column of that name.
    "SELECT (name).md5 FROM customers",
    "SELECT ('server_version'::text).current_setting FROM orders",
    "SELECT (c.*).to_json FROM customers c",
    "SELECT c.to_json FROM customers c",
    "SELECT customers.pg_typeof FROM customers",
    "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id ORDER BY c.to_json",
    "SELECT id FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE c.row_to_json IS NOT NULL)",
    "SELECT g.pg_sleep FROM generate_series(1, 2) AS g",
    "SELECT generate_series.pg_sleep FROM generate_series(1, 2)",
    "SELECT pg_sleep.pg_sleep FROM generate_series(1, 2) AS pg_sleep(x)",
    "SELECT g.pg_sleep FROM orders o, LATERAL generate_series(1, o.id) AS g",
    "SELECT public.orders.id FROM orders",
    # The rows of a subquery or CTE: a connected database can have functions of its own that accept them.
    "SELECT t.to_json FROM (SELECT id FROM orders) t",
    "SELECT t.to_json FROM (SELECT * FROM orders) t",
    "SELECT t.to_json FROM (SELECT 'to_json' FROM orders) t",
    "SELECT t.to_json FROM (SELECT z.to_json + 1 FROM (SELECT 1 AS to_json) z) t",
    "SELECT v.to_json FROM (VALUES (1)) AS v(id)",
    "SELECT l.to_json FROM orders o CROSS JOIN LATERAL (SELECT 1 AS to_json) AS l(n)",
    "SELECT t.to_json FROM (SELECT l.* FROM LATERAL (SELECT 1 AS to_json) AS l(n)) t",
    "WITH a(to_json) AS (SELECT 1) SELECT b.to_json FROM a AS b(k)",
    "WITH a AS (SELECT 1 AS to_json) SELECT a.to_json FROM orders",
    "WITH RECURSIVE a AS (SELECT 1 AS n UNION ALL SELECT a.to_json FROM a) SELECT n FROM a",
    "SELECT t.to_json FROM (SELECT * FROM (SELECT 1 AS to_json) a NATURAL JOIN (SELECT 1 AS to_json) b) AS t(x)",
    # Inside FROM and WITH, PostgreSQL does not see what stands beside it. It takes the same name from further out.
    "SELECT (SELECT x.v FROM (SELECT t.pg_sleep AS v) x, (SELECT 1 AS pg_sleep) t) FROM generate_series(1, 1) AS t",
    "SELECT (WITH c AS (SELECT t.pg_sleep AS v) SELECT c.v FROM c, (SELECT 1 AS pg_sleep) t) FROM generate_series(1, 1) t",
    "SELECT (SELECT 1 FROM (SELECT 1) a JOIN (SELECT 1) b ON t.pg_sleep IS NULL, (SELECT 1 AS pg_sleep) t) "
    "FROM generate_series(1, 1) AS t",
    "SELECT (SELECT 1 FROM generate_series(1, LENGTH(t.pg_sleep)), (SELECT 1 AS pg_sleep) t) FROM generate_series(1, 1) t",
    # The alias of the join hides t, so this t is the one further out.
    "SELECT (SELECT t.pg_sleep FROM ((SELECT 1 AS pg_sleep) t CROSS JOIN orders) AS j) FROM generate_series(1, 1) AS t",
    "SELECT (SELECT t.pg_sleep FROM (((SELECT 1 AS pg_sleep) t CROSS JOIN (SELECT 1) u)) AS j) FROM generate_series(1, 1) t",
    # PostgreSQL reads only 63 bytes of a name, and folds only A to Z.
    f"SELECT (SELECT {LONG}x.pg_sleep FROM generate_series(1, 1) {LONG}y) FROM (SELECT 1 AS pg_sleep) {LONG}x",
    'SELECT (SELECT É.pg_sleep FROM (SELECT 1 AS pg_sleep) "é") FROM generate_series(1, 1) AS É',
    'WITH "é" AS (SELECT 1) SELECT * FROM É',
    # Other functions than generate_series() in FROM, also without parentheses.
    "SELECT t.current_setting FROM LOWER('server_version') AS t",
    "SELECT t.a FROM ROWS FROM (generate_series(1, 2), LOWER('x')) AS t(a, b)",
    "SELECT * FROM LATERAL system_user AS r",
    "SELECT * FROM current_role",
    'WITH "current_user" AS (SELECT 1 AS a) SELECT * FROM current_user',
    "SELECT * FROM pg_catalog.generate_series(1, 2)",
    # These need no parentheses.
    "SELECT current_role FROM orders",
    "SELECT user FROM orders",
    "SELECT SYSTEM_USER FROM orders",
    "SELECT COUNT(*) FROM orders WHERE status OPERATOR(pg_catalog.~) '^comp'",
    'SELECT "Btrim"(status) FROM orders',
    "SELECT SCOPE_RESOLUTION(status) FROM orders",
])
def test_functions_cannot_be_reached_by_another_way_of_writing(sql):
    with pytest.raises(UnsafeQueryError, match="not allowed|only function allowed|does not exist. The columns of|missing from FROM"):
        validate_read_query(sql, TABLES, 100)


@pytest.mark.parametrize("sql", [
    "SELECT c.name, o.total_amount FROM customers c JOIN orders o ON o.customer_id = c.id ORDER BY o.id",
    "SELECT ORDERS.ID, orders.Status FROM Orders",
    "SELECT o.* FROM orders o",
    "SELECT o.a, o.order_date FROM orders AS o(a, b)",
    "SELECT p.id, c.name FROM (orders p JOIN customers c ON c.id = p.customer_id) JOIN order_items i ON i.order_id = p.id",
    "SELECT d, d.d FROM generate_series(1, 2) AS d",
    "SELECT generate_series.generate_series FROM generate_series(1, 2)",
    "SELECT g.g, g.ordinality FROM generate_series(1, 2) WITH ORDINALITY AS g",
    "SELECT g.day FROM generate_series('2025-01-01'::date, '2025-02-01'::date, INTERVAL '1 day') AS g(day)",
    # The same alias for a series in a CTE and for something else outside it.
    "WITH days AS (SELECT d::date AS day FROM generate_series('2025-01-01'::date, '2025-02-01'::date, '1 day') AS d) "
    "SELECT d.day, COUNT(o.id) FROM days d LEFT JOIN orders o ON o.order_date = d.day GROUP BY d.day",
    "SELECT c.name FROM customers c WHERE EXISTS (SELECT 1 FROM order_items c WHERE c.quantity > 1)",
    # The alias of a subquery used inside it as well: LATERAL and functions see what stands before them in FROM.
    "SELECT c.name, c.n FROM (SELECT c.name, x.n FROM customers c CROSS JOIN LATERAL (SELECT COUNT(*) AS n FROM orders o "
    "WHERE o.customer_id = c.id) x) c",
    "SELECT b.d FROM (SELECT g.d FROM (SELECT MIN(order_date) AS lo, MAX(order_date) AS hi FROM orders) b "
    "CROSS JOIN generate_series(b.lo, b.hi, INTERVAL '1 day') AS g(d)) b",
    "SELECT b.status FROM (SELECT a.* FROM orders a) AS b(k)",
    "SELECT p.name FROM products p JOIN (SELECT i.product_id FROM order_items i JOIN orders p ON p.id = i.order_id "
    "AND p.status = 'completed') x ON x.product_id = p.id",
    "SELECT p.name FROM products p JOIN (SELECT i.product_id FROM orders p JOIN order_items i ON p.id = i.order_id "
    "AND p.status = 'completed') x ON x.product_id = p.id",
    "SELECT t.count, t.sum, t.status FROM (SELECT status, COUNT(*), SUM(total_amount) FROM orders GROUP BY 1) t",
    "SELECT t.id, t.name FROM (SELECT o.*, c.name FROM orders o JOIN customers c ON c.id = o.customer_id) t",
    "SELECT t.id, t.date_trunc FROM (SELECT id::text, DATE_TRUNC('month', order_date)::date FROM orders) t",
    "SELECT t.status, t.min, t.name FROM (SELECT (o.status), (SELECT MIN(id) FROM orders), CASE WHEN o.id > 1 THEN 'x' "
    "ELSE c.name END FROM orders o JOIN customers c ON c.id = o.customer_id) t",
    'SELECT t."?column?" FROM (SELECT id + 1 FROM orders) t',
    "WITH a AS (SELECT * FROM orders), b(k, v) AS (SELECT id, 1 FROM a) SELECT a.id, b.k, b.v FROM a JOIN b ON a.id = b.k",
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT n.i + 1 FROM n WHERE n.i < 5) SELECT n.i FROM n",
    "WITH RECURSIVE a AS (SELECT * FROM customers WHERE id = 1 UNION ALL SELECT c.* FROM customers c JOIN a "
    "ON c.id = a.id + 1 WHERE c.id < 4) SELECT a.id, a.name FROM a",
    "SELECT o.id, l.n FROM orders o CROSS JOIN LATERAL (SELECT COUNT(*) AS n FROM order_items i WHERE i.order_id = o.id) l",
    "SELECT o.id, v.x FROM orders o CROSS JOIN LATERAL (VALUES (o.id), (o.customer_id)) AS v(x)",
    "SELECT v.id, v.label FROM (VALUES (1, 'a')) AS v(id, label)",
    "SELECT u.id FROM ((SELECT id FROM orders)) AS u",
    "SELECT u.id FROM ((SELECT id FROM orders) UNION (SELECT id FROM customers)) AS u",
    "SELECT u.name FROM (SELECT name FROM customers UNION SELECT p.name FROM products p) u ORDER BY u.name",
    "SELECT (SELECT MAX(i.quantity) FROM order_items i WHERE i.order_id = o.id) FROM orders o",
    "SELECT x.n FROM (SELECT o.id AS n FROM orders o JOIN customers c USING (id)) x",
    "SELECT order_date::datetime, status::bpchar FROM orders",
    "SELECT id AS Übersicht, status AS \"ملک کے حساب سے مکمل شدہ آرڈرز کی کل آمدنی\" FROM orders ORDER BY Übersicht",
    "WITH a AS (SELECT id FROM orders) (SELECT a.id FROM a) UNION ALL (SELECT a.id FROM a)",
])
def test_ordinary_ways_to_name_a_source_still_work(sql):
    validate_read_query(sql, TABLES, 100)


def test_an_unknown_column_of_a_table_is_a_mistake_and_not_a_refusal():
    with pytest.raises(UnknownNameError, match="The columns of c are: id, name, email, country, segment, created_at"):
        validate_read_query("SELECT c.phone FROM customers c", TABLES, 100)
    with pytest.raises(UnknownNameError, match="c is missing from FROM"):
        validate_read_query("SELECT c.name FROM orders o", TABLES, 100)
    with pytest.raises(UnknownNameError, match="c39 and 20 more"):
        validate_read_query("SELECT wide.nope FROM wide", {"wide": [f"c{i}" for i in range(60)]}, 100)


def test_mod_keeps_its_place_in_a_calculation():
    """Without the parentheses PostgreSQL reads id * customer_id % 2 as (id * customer_id) % 2."""
    sql = validate_read_query("SELECT id * MOD(customer_id, 2), 10 / MOD(id, MOD(7, 4)) FROM orders", TABLES, 101)
    assert sql == "SELECT id * (customer_id % 2), 10 / (id % (7 % 4)) FROM orders LIMIT 101"
    assert validate_read_query("SELECT 5 * -MOD(id, 7) FROM orders", TABLES, 101) == (
        "SELECT 5 * -(id % 7) FROM orders LIMIT 101")
    assert validate_read_query("SELECT id NOT IN (1) IS NULL FROM orders", TABLES, 101) == (
        "SELECT (NOT id IN (1)) IS NULL FROM orders LIMIT 101")


def test_a_query_that_is_nested_too_deeply_is_refused():
    with pytest.raises(UnsafeQueryError, match="nested too deeply"):
        validate_read_query(f"SELECT {'(' * 500}1{')' * 500} FROM orders", TABLES, 100)


@pytest.mark.parametrize("sql", [
    "SELECT 1259::regclass::text FROM orders",
    "SELECT CAST('orders' AS regclass) FROM orders",
    "SELECT 'orders'::pg_catalog.regclass FROM orders",
    "SELECT 10::\"regrole\" FROM orders",
    "SELECT regproc 'now' FROM orders",
    "SELECT id::oid FROM orders",
    "SELECT id::my_type FROM orders",
])
def test_rejects_types_that_look_up_names_in_the_catalog(sql):
    with pytest.raises(UnsafeQueryError, match="The type .* is not allowed"):
        validate_read_query(sql, TABLES, 100)


@pytest.mark.parametrize("limit", ["FETCH FIRST 1 ROWS WITH TIES", "FETCH FIRST ROW ONLY", "LIMIT (SELECT 5)", "LIMIT ALL"])
def test_a_limit_that_is_not_a_plain_number_is_kept_and_capped(limit):
    """WITH TIES returned every row with the same value, however many there were."""
    sql = validate_read_query(f"SELECT id FROM orders ORDER BY status {limit}", TABLES, 101)
    assert sql.startswith("SELECT * FROM (SELECT id FROM orders ORDER BY status ") and sql.endswith(") AS capped LIMIT 101")


@pytest.mark.parametrize("sql", [
    "(SELECT id FROM orders LIMIT 5)",  # a second LIMIT behind the parentheses would be an error
    "(SELECT id FROM orders) ORDER BY id DESC",
    "(SELECT id FROM orders ORDER BY id) OFFSET 3",
    "WITH a AS (SELECT id FROM orders) (SELECT id FROM a) ORDER BY id DESC",
])
def test_a_query_in_parentheses_is_capped_as_a_whole(sql):
    assert validate_read_query(sql, TABLES, 101) == f"SELECT * FROM ({sql}) AS capped LIMIT 101"


@pytest.mark.parametrize("sql", [
    "SELECT rolname FROM pg_roles WHERE EXISTS (WITH pg_roles AS (SELECT 1 AS a) (SELECT a FROM pg_roles) ORDER BY a)",
    "(WITH pg_roles AS (SELECT 1 AS a) SELECT a FROM pg_roles) UNION ALL SELECT 1 FROM pg_roles",
    "WITH a AS (SELECT * FROM pg_roles), pg_roles AS (SELECT 1) SELECT * FROM a",
    "WITH pg_roles AS (SELECT * FROM pg_roles) SELECT * FROM pg_roles",
])
def test_a_cte_hides_a_table_only_where_postgresql_sees_the_cte(sql):
    with pytest.raises(UnsafeQueryError, match="outside the exposed schema: pg_roles"):
        validate_read_query(sql, TABLES, 100)


def test_table_names_are_compared_exactly():
    assert validate_read_query('SELECT * FROM "Orders"', {"Orders": ["id"]}, 5) == 'SELECT * FROM "Orders" LIMIT 5'
    with pytest.raises(UnsafeQueryError, match="outside the exposed schema: orders"):
        validate_read_query("SELECT * FROM Orders", {"Orders": ["id"]}, 5)


@pytest.mark.parametrize("sql, message", [
    ("SELECT id FROM orders AS g\0", "could not be parsed"),  # PostgreSQL would stop reading before the LIMIT
    ("SELECT '\ud800' FROM orders", "could not be parsed"),
    ("SELECT DATE_PART('', order_date) FROM orders", "could not be parsed"),
    ("SELECT DATE_TRUNC('day', order_date, 'UTC') FROM orders", "AT TIME ZONE"),  # sqlglot drops the time zone
    ("WITH a AS (SELECT 1) (WITH orders AS (SELECT 2) SELECT * FROM orders)", "The second WITH"),  # sqlglot drops the second
    ("SELECT 1 FROM orders o JOIN LATERAL (SELECT 1 AS a) l JOIN customers c ON true ON true", "one ON after each join"),
    ("SELECT id FROM orders ORDER BY :id", "could not be parsed"),  # sqlglot fails with an AttributeError
    ("SELECT * FROM orders PIVOT(COUNT(id) FOR status IN ('a')) AS p", "PIVOT"),  # sqlglot drops all of it
])
def test_sql_that_would_lose_a_part_is_refused(sql, message):
    with pytest.raises(UnsafeQueryError, match=message):
        validate_read_query(sql, TABLES, 100)


def test_a_limit_with_thousands_of_digits_is_capped():
    assert validate_read_query(f"SELECT id FROM orders LIMIT {'9' * 5000}", TABLES, 101).endswith(") AS capped LIMIT 101")


def test_checking_does_not_get_slower_with_every_cte():
    """Each CTE reads the one before twice. Working its columns out again each time doubled the work per step."""
    steps = ", ".join(f"c{i} AS (SELECT * FROM c{i - 1} a, c{i - 1} b)" for i in range(1, 40))
    started = time.perf_counter()
    validate_read_query(f"WITH c0 AS (SELECT id FROM orders), {steps} SELECT c39.id FROM c39", TABLES, 100)
    assert time.perf_counter() - started < 5
