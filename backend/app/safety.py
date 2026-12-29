import itertools
import string
from collections.abc import Iterator, Mapping, Sequence

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.tokens import TokenType


class UnsafeQueryError(ValueError):
    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        # False when the SQL tries to change data: asking the model again could turn a request to delete
        # or update into an unrelated SELECT that looks like an answer.
        self.retryable = retryable


class UnknownNameError(UnsafeQueryError):
    """A column or source that does not exist: a mistake in the SQL, reported like PostgreSQL's own error for it."""

    def __init__(self, message: str, sqlstate: str):
        super().__init__(message)
        self.sqlstate = sqlstate


# Function nodes as sqlglot parses them for PostgreSQL. Anything not listed is rejected, which keeps
# server-side functions (file access, session control, SQL-in-a-string helpers, metadata) out of reach.
# The database role is the primary control; this list is defense in depth.
ALLOWED_FUNCTIONS = {
    # aggregates
    "Count", "Sum", "Avg", "Min", "Max", "Stddev", "StddevPop", "StddevSamp", "Variance", "VariancePop",
    "PercentileCont", "PercentileDisc", "Mode", "GroupConcat", "ArrayAgg", "LogicalAnd", "LogicalOr",
    # math
    "Abs", "Ceil", "Floor", "Round", "Sqrt", "Pow", "Ln", "Log", "Exp", "Sign", "IntDiv",
    # date and time
    "TimestampTrunc", "DateTrunc", "Extract", "TimeToStr", "StrToTime", "StrToDate", "Date", "CurrentDate",
    "CurrentTimestamp", "CurrentTime", "DateAdd", "DateSub", "DateDiff", "TsOrDsToDate",
    # conditionals, casts and subquery tests
    "Case", "If", "Coalesce", "Nullif", "Greatest", "Least", "Cast", "TryCast", "Exists",
    # strings
    "Lower", "Upper", "Trim", "Length", "Concat", "ConcatWs", "Substring", "Replace", "Initcap", "Left",
    "Right", "Pad", "StrPosition", "SplitPart",
    # window functions
    "RowNumber", "Rank", "DenseRank", "PercentRank", "CumeDist", "Ntile", "Lag", "Lead", "FirstValue",
    "LastValue", "NthValue",
    # set-returning helpers used for calendars and gap filling
    "GenerateSeries", "ExplodingGenerateSeries",
}
# PostgreSQL functions that sqlglot does not model and parses as anonymous calls.
ALLOWED_ANONYMOUS_FUNCTIONS = {"age", "date_part", "to_char", "to_date", "make_date", "justify_interval",
                               "btrim", "ltrim", "rtrim", "char_length", "width_bucket"}
# PostgreSQL calls these without parentheses. sqlglot reads some of them as the name of a column, and all of them as
# the name of a table after FROM.
FUNCTIONS_WITHOUT_PARENTHESES = {"current_user", "current_role", "user", "session_user", "system_user",
                                 "current_schema", "current_catalog", "current_date", "current_time",
                                 "current_timestamp", "localtime", "localtimestamp"}
# Types a query may cast to. Others are rejected: regclass and its relatives look up names of tables and roles.
# sqlglot writes the last line as SMALLINT, TIMESTAMP and VARCHAR.
ALLOWED_TYPES = {"SMALLINT", "INT", "BIGINT", "DECIMAL", "FLOAT", "DOUBLE", "MONEY", "BOOLEAN", "CHAR", "BPCHAR",
                 "VARCHAR", "TEXT", "DATE", "TIME", "TIMETZ", "TIMESTAMP", "TIMESTAMPTZ", "INTERVAL", "UUID", "ARRAY",
                 "TINYINT", "DATETIME", "NVARCHAR"}
# A column without an alias is named after the function or type it was made with: SELECT COUNT(*) gives count. These
# are the allowed ones, as PostgreSQL names them.
NAMES_WITHOUT_ALIAS = {
    "count", "sum", "avg", "min", "max", "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp",
    "percentile_cont", "percentile_disc", "mode", "string_agg", "array_agg", "bool_and", "bool_or", "every",
    "abs", "ceil", "ceiling", "floor", "round", "sqrt", "power", "pow", "ln", "log", "exp", "sign", "mod", "div",
    "date_trunc", "extract", "date_part", "to_char", "to_date", "to_timestamp", "make_date", "age", "now", "timezone",
    "current_date", "current_time", "current_timestamp", "case", "coalesce", "nullif", "greatest", "least", "exists",
    "lower", "upper", "btrim", "ltrim", "rtrim", "length", "char_length", "character_length", "concat", "concat_ws",
    "substring", "substr", "replace", "initcap", "left", "right", "lpad", "rpad", "position", "strpos", "split_part",
    "row_number", "rank", "dense_rank", "percent_rank", "cume_dist", "ntile", "lag", "lead", "first_value",
    "last_value", "nth_value", "generate_series", "int2", "int4", "int8", "numeric", "float4", "float8", "money",
    "bool", "bpchar", "varchar", "text", "date", "time", "timetz", "timestamp", "timestamptz", "interval", "uuid",
    "?column?",
}
MAX_NAME_BYTES = 63  # PostgreSQL cuts longer names
MAX_COLUMNS = 1664  # PostgreSQL's limit for the columns of a query
MAX_REWRITES = 5


def _date_trunc(args: list) -> exp.Expression:
    if len(args) > 2:  # sqlglot would drop the time zone without a word, and the days would start at another hour
        raise UnsafeQueryError("The time zone in DATE_TRUNC is not allowed. "
                               "Write DATE_TRUNC('day', x AT TIME ZONE 'UTC') instead.")
    return Postgres.Parser.FUNCTIONS["DATE_TRUNC"](args)


class _Dialect(Postgres):
    class Parser(Postgres.Parser):
        FUNCTIONS = {**Postgres.Parser.FUNCTIONS, "DATE_TRUNC": _date_trunc}


def _function_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Func) and not isinstance(node, exp.Anonymous):
        return node.sql_name()
    return node.name or node.key


def _check_functions(tree: exp.Expression) -> None:
    for node in tree.find_all(exp.Func, exp.IntDiv, exp.ScopeResolution):  # the last two are calls too
        if isinstance(node, exp.Connector):  # AND / OR are modelled as functions
            continue
        if isinstance(node, exp.Anonymous):
            quoted = isinstance(node.this, exp.Identifier) and node.this.quoted  # "Age" is another function than age
            allowed = node.name.casefold() in ALLOWED_ANONYMOUS_FUNCTIONS and not quoted
        else:
            allowed = type(node).__name__ in ALLOWED_FUNCTIONS
        if not allowed:
            raise UnsafeQueryError(f"The function {_function_name(node)}() is not allowed.")


def _check_values(tree: exp.Expression) -> None:
    """Refuse the ways to reach a function or the catalog that do not look like a function call or a table."""
    if tree.find(exp.ByteString):  # sqlglot does not write their backslashes back correctly
        raise UnsafeQueryError("The string form E'...' is not allowed. Use a plain string.")
    for data_type in tree.find_all(exp.DataType):
        if getattr(data_type.this, "name", None) not in ALLOWED_TYPES:
            raise UnsafeQueryError(f"The type {data_type.sql(dialect='postgres')} is not allowed.")
    if tree.find(exp.Dot):  # PostgreSQL runs (value).name as name(value) when there is no such field
        raise UnsafeQueryError("The field access (value).name is not allowed. "
                               "If the name is that of a column, write it in double quotes.")
    if tree.find(exp.Operator):
        raise UnsafeQueryError("The form OPERATOR(...) is not allowed.")
    if tree.find(exp.Pivot):  # not PostgreSQL, and sqlglot leaves it out when it writes the query
        raise UnsafeQueryError("The form PIVOT is not allowed. Use SUM(...) FILTER (WHERE ...) instead.")
    if any(lateral.args.get("joins") for lateral in tree.find_all(exp.Lateral)):  # JOIN LATERAL a JOIN b ON ... ON ...
        raise UnsafeQueryError("The join right after LATERAL (...) needs its own ON. Write one ON after each join.")
    for node in tree.find_all(exp.Column, exp.Table):
        name = node.this
        if isinstance(name, exp.Identifier) and not name.quoted and not node.args.get("table") \
                and name.name.casefold() in FUNCTIONS_WITHOUT_PARENTHESES:
            raise UnsafeQueryError(f"The function {name.name} is not allowed here. "
                                   f'If it is the name of a column, write "{name.name.lower()}" in double quotes.')


def _check_names(tree: exp.Expression, allowed_tables: Mapping[str, Sequence[str]]) -> None:
    """Every table must be allowed, unless the name refers to a CTE that is visible where it is used, and every column
    written as source.name must exist in that source. The query's structure must hold nothing this does not know."""
    tree = _with_names_as_postgres_reads_them(tree)
    sources = [source for select in tree.find_all(exp.Select) for part in _from_parts(select)
               for source in _sources(part)]
    for source in sources:
        if source.args.get("db") or source.args.get("catalog"):
            raise UnsafeQueryError("Schema-qualified table access is not allowed.")
        if source.alias and _is_join_in_parentheses(source.this):  # the alias would hide the names inside it
            raise UnsafeQueryError("The alias of a join in parentheses is not allowed. Name the tables in it.")
        if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            if source.name not in allowed_tables and not _cte_of(source):
                raise UnsafeQueryError(f"The query references a table outside the exposed schema: {source.name}.")
        elif not (_is_series(source) or isinstance(source, exp.Values) or (
                isinstance(source, (exp.Subquery, exp.Lateral)) and isinstance(source.this, (exp.Query, exp.Values)))):
            raise UnsafeQueryError("The only function allowed in FROM is generate_series().")
    known = {id(source) for source in sources}
    if any(id(table) not in known for table in tree.find_all(exp.Table, exp.Lateral)):  # refuse, do not guess
        raise UnsafeQueryError("The query's structure could not be checked.")
    columns = _Columns(allowed_tables)
    for column in tree.find_all(exp.Column):
        if column.table and not column.is_star:
            _check_column(column, columns)


def _with_names_as_postgres_reads_them(tree: exp.Expression) -> exp.Expression:
    """A copy in which the names of sources and their columns are equal exactly when they are to PostgreSQL."""
    tree = tree.copy()
    to_lower = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
    for identifier in tree.find_all(exp.Identifier):
        name = identifier.name if identifier.quoted else identifier.name.translate(to_lower)
        parent = identifier.parent
        if name.isascii():
            name = name[:MAX_NAME_BYTES]
        elif isinstance(parent, exp.Alias) or (isinstance(parent, exp.Column) and not parent.table):
            pass  # the title of a column in the result: it does not say where something comes from
        elif len(name.encode()) > MAX_NAME_BYTES or (not identifier.quoted and name != name.lower()):
            # How these are cut and folded depends on the database's encoding.
            raise UnsafeQueryError(f"The name {identifier.name} is not allowed for a table, an alias or its column. "
                                   "Use a short name in lower case.")
        identifier.set("this", name)
    return tree


def _cte_of(table: exp.Table) -> exp.CTE | None:
    """The CTE the name refers to, found as PostgreSQL does. A non-recursive CTE cannot see itself or later ones, so in
    WITH t AS (SELECT * FROM t) the inner t is the real table t, and a CTE defined inside a subquery is not visible
    outside it."""
    node: exp.Expression = table
    while node.parent:
        inside, node = node, node.parent
        if isinstance(node, exp.With):
            visible = node.expressions if node.args.get("recursive") else node.expressions[:inside.index]
        else:
            with_ = node.args.get("with_")
            visible = with_.expressions if with_ and with_ is not inside else []
        for cte in visible:
            if cte.alias == table.name:
                return cte
    return None


def _is_series(source: exp.Expression) -> bool:
    return isinstance(source, (exp.Table, exp.Lateral)) and isinstance(source.this, exp.GenerateSeries)


def _is_join_in_parentheses(node: exp.Expression) -> bool:
    if isinstance(node, exp.Subquery) and not node.alias and not node.args.get("joins"):
        return _is_join_in_parentheses(node.this)
    return isinstance(node, (exp.Table, exp.Subquery)) or bool(isinstance(node, exp.Values) and node.alias)


def _from_parts(select: exp.Select) -> list[exp.Expression]:
    from_ = select.args.get("from_")
    return [*([from_] if from_ else []), *(select.args.get("joins") or []), *(select.args.get("laterals") or [])]


def _sources(part: exp.Expression) -> Iterator[exp.Expression]:
    """What one part of FROM reads from: a table, function, subquery or VALUES, or all of a join in parentheses."""
    if isinstance(part, (exp.From, exp.Join)):
        yield from _sources(part.this)
        return
    if isinstance(part, exp.Subquery) and not part.alias and _is_join_in_parentheses(part.this):
        yield from _sources(part.this)
    else:
        yield part
    for join in part.args.get("joins") or []:
        yield from _sources(join)


def _source_name(source: exp.Expression) -> str:
    return source.alias or ("generate_series" if _is_series(source) else source.name)


class _Columns:
    """The names of the columns of each source in one query. A name that cannot be worked out is None or left out."""

    def __init__(self, tables: Mapping[str, Sequence[str]]):
        self._tables = tables
        self._queries: dict[int, tuple[list[str | None], bool]] = {}

    def of_source(self, source: exp.Expression) -> tuple[list[str | None], bool]:
        """The names, and whether they are all there and in order."""
        cte = _cte_of(source) if isinstance(source, exp.Table) and not _is_series(source) else None
        if _is_series(source):
            names, complete = [_source_name(source), *(["ordinality"] if source.args.get("ordinality") else [])], True
        elif cte:
            names, complete = self._renamed(cte, *self._of_query(cte.this))
        elif isinstance(source, exp.Table):
            names, complete = list(self._tables[source.name]), True
        else:
            names, complete = self._of_query(source if isinstance(source, exp.Values) else source.this)
        return self._renamed(source, names, complete)

    @staticmethod
    def _renamed(source: exp.Expression, names: list, complete: bool) -> tuple[list[str | None], bool]:
        """FROM orders AS o(a, b) renames the first two columns."""
        first = source.alias_column_names
        return ([*first, *(names[len(first):] if complete else [])], complete) if first else (names, complete)

    def _of_query(self, query: exp.Expression) -> tuple[list[str | None], bool]:
        if id(query) not in self._queries:
            self._queries[id(query)] = [], False  # for a CTE that reads from itself
            self._queries[id(query)] = self._work_out(query)
        return self._queries[id(query)]

    def _work_out(self, query: exp.Expression) -> tuple[list[str | None], bool]:
        if isinstance(query, (exp.Subquery, exp.SetOperation)):  # a UNION takes its names from the first query
            return self._of_query(query.this)
        if isinstance(query, exp.Values):
            return [f"column{i}" for i, _ in enumerate(query.expressions[0].expressions, 1)], True
        if not isinstance(query, exp.Select):
            return [], False
        names: list[str | None] = []
        complete = True
        for item in query.expressions:
            if item.is_star:
                of_all = not isinstance(item, exp.Column)
                for source in (source for part in _from_parts(query) for source in _sources(part)):
                    if of_all or _source_name(source) == item.table:
                        found, all_found = self.of_source(source)
                        names += found
                        complete = complete and all_found and len(names) <= MAX_COLUMNS
                        if not complete:
                            names = list(dict.fromkeys(names))  # or a chain of CTEs could double them at each step
                merged = any(join.args.get("using") or join.args.get("method") for join in query.find_all(exp.Join))
                complete = complete and not (of_all and merged)  # * has the columns that are joined on once, and first
            else:
                names.append(self._name_of(item))
        return (names, True) if complete else (list(dict.fromkeys(names)), False)

    def _name_of(self, item: exp.Expression) -> str | None:
        if isinstance(item, exp.Alias):
            return item.alias
        while isinstance(item, (exp.Paren, exp.Cast)):  # id::text is still called id
            item = item.this
        if isinstance(item, exp.Column):
            return item.name
        if isinstance(item, exp.Case) and item.args.get("default"):
            return self._name_of(item.args["default"])
        if isinstance(item, exp.Subquery):
            names, complete = self._of_query(item)
            return names[0] if names and complete else None
        return None  # named after a function or type: see NAMES_WITHOUT_ALIAS


def _check_column(column: exp.Column, columns: _Columns) -> None:
    """A column written as source.name must exist in that source: PostgreSQL runs name(source) if it does not."""
    source_name, name, found, lateral = column.table, column.name, False, False
    if column.db:
        raise UnsafeQueryError(f"The column {source_name}.{name} is not allowed with a schema in front of it.")
    below = inside = node = column
    while node.parent:
        below, inside, node = inside, node, node.parent
        lateral = lateral or isinstance(inside, exp.Lateral) or _is_series(inside)
        if not isinstance(node, exp.Select):
            continue
        sees_before, lateral = lateral, False
        if isinstance(inside, exp.With):  # a CTE does not see the FROM beside it
            continue
        parts = _from_parts(node)
        # Inside FROM, PostgreSQL may not see what stands beside it and take the same name from further out. So unless
        # it is sure to see the source, every source of that name has to have the column.
        sure = parts
        if isinstance(inside, exp.Join) and below.arg_key == "on":
            sure = _joined_with(node, inside)
        elif isinstance(inside, (exp.From, exp.Join, exp.Lateral)):
            sure = list(itertools.takewhile(lambda part: part is not inside, parts)) if sees_before else []
        done = False
        for part in parts:
            for source in _sources(part):
                if _source_name(source) == source_name:
                    _check_column_of(source, source_name, name, columns)
                    found = True
                    done = done or any(part is other for other in sure)
        if done:
            return
    if not found:
        raise UnknownNameError(f"The column {source_name}.{name} cannot be used: {source_name} is missing from FROM.",
                               sqlstate="42P01")


def _joined_with(select: exp.Select, join: exp.Join) -> list[exp.Expression]:
    """What the ON of a join sees for certain: its own table and those joined before it, back to the last comma."""
    joins, index = select.args["joins"], join.index
    seen = [join]
    while index >= 0 and any(joins[index].args.get(key) for key in ("side", "kind", "method", "on", "using")):
        index -= 1
        seen.append(joins[index] if index >= 0 else select.args["from_"])
    return seen


def _check_column_of(source: exp.Expression, source_name: str, name: str, columns: _Columns) -> None:
    known, complete = columns.of_source(source)
    if name in known:
        return
    is_table = isinstance(source, exp.Table) and not _cte_of(source)
    if not is_table and not _is_series(source) and name in NAMES_WITHOUT_ALIAS:
        return  # either a column without an alias or a function that may be called anyway
    names = [column for column in known if column]
    more = f" and {len(names) - 40} more" if len(names) > 40 else ""
    hint = "" if complete and len(names) == len(known) else " Give the others a name with AS."
    raise UnknownNameError(f"The column {source_name}.{name} does not exist. "
                           f"The columns of {source_name} are: {', '.join(names[:40])}{more}.{hint}", sqlstate="42703")


def _literal_int(node: exp.Expression | None) -> int | None:
    if isinstance(node, exp.Literal) and not node.is_string and node.this.isdigit() and len(node.this) < 19:
        return int(node.this)
    return None


def _apply_row_limit(tree: exp.Query, row_limit: int) -> exp.Query:
    """Cap the rows returned without loosening a smaller LIMIT the query already has."""
    existing = tree.args.get("limit")
    if existing is None and not isinstance(tree, exp.Subquery):
        return tree.limit(row_limit)
    current = options = None
    if existing is not None:
        current = _literal_int(existing.args.get("count" if isinstance(existing, exp.Fetch) else "expression"))
        options = existing.args.get("limit_options")
    if current is None or (options and (options.args.get("with_ties") or options.args.get("percent"))):
        # Not a plain number of rows: FETCH FIRST 1 ROW WITH TIES can return the whole table. Keep it and cap the
        # result. The same goes for a query in parentheses, which can have a LIMIT inside them.
        capped = exp.Subquery(this=tree, alias=exp.TableAlias(this=exp.to_identifier("capped")))
        return exp.select("*").from_(capped).limit(row_limit)
    return tree if current <= row_limit else tree.limit(row_limit)


def _parse_and_check(sql: str, allowed_tables: Mapping[str, Sequence[str]]) -> exp.Query:
    if "\0" in sql:  # PostgreSQL would stop reading there
        raise UnsafeQueryError("The generated SQL could not be parsed.")
    dialect = _Dialect()
    tokens = dialect.tokenize(sql)
    statements = dialect.parser().parse(tokens, sql)

    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1:
        raise UnsafeQueryError("Only one SQL statement is allowed.")
    tree = statements[0]
    # In WITH a AS (...) (WITH b AS (...) SELECT ...), which PostgreSQL refuses, sqlglot leaves out b without a word.
    withs = sum(token.token_type == TokenType.WITH and following.text.upper() not in ("ORDINALITY", "TIES", "TIME")
                for token, following in zip(tokens, tokens[1:]))
    if withs > sum(1 for _ in tree.find_all(exp.With)):
        raise UnsafeQueryError("The second WITH clause is not allowed. Put all CTEs in the first one.")
    if not isinstance(tree, exp.Query) or isinstance(tree, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
        raise UnsafeQueryError("Only read-only SELECT queries are allowed.", retryable=False)
    if any(tree.find(kind) for kind in (exp.DDL, exp.DML, exp.Into, exp.Lock)):
        raise UnsafeQueryError("The query contains a write or locking operation.", retryable=False)

    _check_functions(tree)
    _check_values(tree)
    _check_names(tree, allowed_tables)
    return tree


def _add_missing_parentheses(tree: exp.Expression) -> None:
    """sqlglot writes x * MOD(a, b) as x * a % b, which PostgreSQL reads as (x * a) % b, and x NOT IN (1) IS NULL as
    NOT x IN (1) IS NULL, which it reads as NOT (x IN (1) IS NULL)."""
    for node in tree.find_all(exp.Mod, exp.Not):
        parent, second = node.parent, node.arg_key == "expression"
        if isinstance(node, exp.Not):
            needed = isinstance(parent, exp.Is)
        else:
            needed = isinstance(parent, exp.Neg) or (second and isinstance(parent, (exp.Mul, exp.Div, exp.Mod)))
        if needed:
            parent.set(node.arg_key, exp.Paren(this=node))


def validate_read_query(sql: str, allowed_tables: Mapping[str, Sequence[str]], row_limit: int) -> str:
    """Parse a single read query, restrict it to known tables, columns and safe functions, then cap its output.

    allowed_tables maps each table to its columns. The SQL that runs is written from the checked tree, and sqlglot does
    not always write back what it read: text from a comment or a string can end up outside it. So what was written is
    read and checked again, until reading it and writing it changes nothing.
    """
    try:
        sql.encode()  # half a character, as in "\ud800", cannot be sent to PostgreSQL
        for _ in range(MAX_REWRITES):
            tree = _parse_and_check(sql, allowed_tables)
            _add_missing_parentheses(tree)
            # Without comments: their text is not part of the checked tree, and "*/" in a line comment would end it.
            written = tree.sql(dialect="postgres", comments=False)
            if written == sql:
                capped = _apply_row_limit(tree, row_limit).sql(dialect="postgres", comments=False)
                if capped != f"{written} LIMIT {row_limit}":
                    _parse_and_check(capped, allowed_tables)
                return capped
            sql = written
    except UnsafeQueryError:
        raise
    except RecursionError as exc:
        raise UnsafeQueryError("The query could not be checked: it is nested too deeply.") from exc
    except Exception as exc:  # besides its own errors, sqlglot raises several others for odd input
        raise UnsafeQueryError("The generated SQL could not be parsed.") from exc
    raise UnsafeQueryError("The query could not be checked in the form in which it would run.")
