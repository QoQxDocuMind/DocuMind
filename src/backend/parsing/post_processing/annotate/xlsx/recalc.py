"""XLSX Mức 3: Deterministic Excel formula recalculation & cache-audit engine (pure stdlib).

Replays extracted cell formulas against raw OOXML workbook values to detect:
  - `match`: `computed_value` matches Excel's stored `cached_value`
  - `stale_cache`: stored `cached_value` differs from `computed_value` (e.g. Manual Calc / script edit)
  - `filled_missing_cache`: `cached_value` was absent (e.g. openpyxl-generated workbook) and is now computed
  - `error`: formula evaluates to an Excel error (`#DIV/0!`, `#REF!`, `#VALUE!`, `#N/A`, `#CIRCULAR!`, ...)
  - `unsupported`: formula uses an external/volatile/unimplemented function (safe fallback)
"""

from __future__ import annotations

import calendar
import datetime as _dt
import math
import re
import statistics
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import (
    col_idx_to_letters,
    format_a1_range,
    parse_a1_range,
    parse_a1_ref,
)

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


class _ExcelError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _UnsupportedFormula(Exception):
    pass


# ---------------------------------------------------------------------------
# Tokenizer & Recursive-Descent Parser
# ---------------------------------------------------------------------------

_TOKEN_SPEC = re.compile(
    r"""
    (?P<WS>\s+)
    |(?P<STRING>"(?:""|[^"])*")
    |(?P<ERROR>\#(?:DIV/0!|N/A|NAME\?|NULL!|NUM!|REF!|VALUE!|SPILL!|CALC!))
    |(?P<SHEET_REF>(?:'(?:''|[^'])+'|[A-Za-z_][A-Za-z0-9_.]*)!\$?[A-Z]{1,3}\$?\d{1,7}(?::\$?[A-Z]{1,3}\$?\d{1,7})?)
    |(?P<RANGE>\$?[A-Z]{1,3}\$?\d{1,7}:\$?[A-Z]{1,3}\$?\d{1,7})
    |(?P<CELL>\$?[A-Z]{1,3}\$?\d{1,7}(?!\s*\())
    |(?P<NUMBER>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
    |(?P<IDENT>[A-Za-z_][A-Za-z0-9_.]*)
    |(?P<OP><>|<=|>=|[+\-*/^&=<>%,()])
    """,
    re.VERBOSE,
)


def _tokenize(expr: str) -> list[tuple[str, str]]:
    s = expr.strip()
    if s.startswith("="):
        s = s[1:].strip()
    if not s:
        raise _UnsupportedFormula("empty")
    if "[" in s or "]" in s:
        # External workbook or structured table reference
        raise _UnsupportedFormula("bracket_ref")

    tokens: list[tuple[str, str]] = []
    pos = 0
    n = len(s)
    while pos < n:
        m = _TOKEN_SPEC.match(s, pos)
        if not m:
            raise _UnsupportedFormula(f"unexpected char at {pos}: {s[pos:pos+8]!r}")
        kind = m.lastgroup or ""
        val = m.group()
        pos = m.end()
        if kind == "WS":
            continue
        tokens.append((kind, val))
    tokens.append(("EOF", ""))
    return tokens


# ---------------------------------------------------------------------------
# Scalar & Criteria Helpers
# ---------------------------------------------------------------------------


def _to_number(v: Any) -> float:
    if v is None or v == "":
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return 0.0
        if s.upper() in ("TRUE", "FALSE"):
            return 1.0 if s.upper() == "TRUE" else 0.0
        try:
            return float(s.replace(",", ""))
        except ValueError:
            raise _ExcelError("#VALUE!")
    raise _ExcelError("#VALUE!")


def _to_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return False
    if isinstance(v, (int, float)):
        return v != 0.0
    if isinstance(v, str):
        u = v.strip().upper()
        if u == "TRUE":
            return True
        if u == "FALSE":
            return False
    raise _ExcelError("#VALUE!")


def _to_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _flatten(args: list[Any]) -> list[Any]:
    out: list[Any] = []
    for a in args:
        if isinstance(a, list):
            for row in a:
                if isinstance(row, list):
                    out.extend(row)
                else:
                    out.append(row)
        else:
            out.append(a)
    return out


def _matches_criteria(val: Any, criteria: Any) -> bool:
    if isinstance(criteria, str):
        c = criteria.strip()
        for op in ("<>", "<=", ">=", "<", ">", "="):
            if c.startswith(op):
                rhs_s = c[len(op) :].strip()
                try:
                    lhs_n = _to_number(val)
                    rhs_n = float(rhs_s)
                    if op == "<>":
                        return lhs_n != rhs_n
                    if op == "<=":
                        return lhs_n <= rhs_n
                    if op == ">=":
                        return lhs_n >= rhs_n
                    if op == "<":
                        return lhs_n < rhs_n
                    if op == ">":
                        return lhs_n > rhs_n
                    return lhs_n == rhs_n
                except Exception:
                    ls = _to_str(val).lower()
                    rs = rhs_s.lower()
                    return (ls != rs) if op == "<>" else (ls == rs if op == "=" else False)
        # Wildcard string match
        if "*" in c or "?" in c:
            pat = "^" + re.escape(c).replace(r"\*", ".*").replace(r"\?", ".") + "$"
            return bool(re.match(pat, _to_str(val), re.IGNORECASE))
        try:
            return _to_number(val) == float(c)
        except Exception:
            return _to_str(val).lower() == c.lower()
    if isinstance(criteria, (int, float)) and not isinstance(criteria, bool):
        try:
            return _to_number(val) == float(criteria)
        except Exception:
            return False
    return val == criteria


def _excel_serial_to_date(serial: float, date_system: str) -> _dt.date:
    if date_system == "1904":
        base = _dt.date(1904, 1, 1)
        return base + _dt.timedelta(days=int(serial))
    # Excel 1900 system has the intentional 1900 leap-year bug (day 60 = 1900-02-29)
    days = int(serial)
    base = _dt.date(1899, 12, 31)
    return base + _dt.timedelta(days=days - (1 if days >= 60 else 0))


def _date_to_excel_serial(d: _dt.date, date_system: str) -> int:
    if date_system == "1904":
        return (d - _dt.date(1904, 1, 1)).days
    delta = (d - _dt.date(1899, 12, 31)).days
    return delta + (1 if delta >= 60 else 0)


# ---------------------------------------------------------------------------
# Workbook Evaluator
# ---------------------------------------------------------------------------


_STRUCT_REF_RE = re.compile(
    r"(?P<tname>[A-Za-z_][A-Za-z0-9_.]*)?"
    r"\[\s*(?:"
    r"\[\s*#(?P<spec>All|Data|Headers|Totals|This Row)\s*\]\s*,\s*\[\s*(?P<scol>[^\]]+)\s*\]"
    r"|(?P<at>@)?(?P<col>[^\[\]]+)"
    r")\s*\]"
)


def _rewrite_structured_refs(
    expr: str,
    *,
    sheet: str,
    cur_col: int,
    cur_row: int,
    tables_by_name: dict[str, dict[str, Any]],
    tables_by_sheet: dict[str, list[dict[str, Any]]],
) -> str:
    """Rewrite Excel Structured Table refs (`[@Q1]`, `SalesTable[Total]`, `SalesTable[[#Totals],[Total]]`) to A1."""
    if "[" not in expr or "]" not in expr:
        return expr

    def _find_table(tname: str | None) -> dict[str, Any] | None:
        if tname:
            return tables_by_name.get(tname.lower())
        for tb in tables_by_sheet.get(sheet, []):
            c0, r0, c1, r1 = tb["bounds"]
            if c0 <= cur_col <= c1 and r0 <= cur_row <= r1:
                return tb
        return None

    def _repl(m: re.Match[str]) -> str:
        tname = m.group("tname")
        spec = (m.group("spec") or "").lower()
        col_name = (m.group("scol") or m.group("col") or "").strip()
        is_at = bool(m.group("at")) or spec == "this row"
        # Don't touch external workbook refs like `[1]Sheet1!A1`
        if not tname and col_name.isdigit():
            return m.group(0)
        tb = _find_table(tname)
        if tb is None:
            return m.group(0)
        col_map: dict[str, int] = tb["col_map"]
        c_idx = col_map.get(col_name.lower())
        if c_idx is None:
            return m.group(0)

        _, r0, _, r1 = tb["bounds"]
        hdr_rows = tb["header_rows"]
        tot_rows = tb["totals_rows"]
        data_top = min(r1, r0 + hdr_rows)
        data_bot = max(data_top, r1 - tot_rows)
        t_sheet = tb["sheet"]
        prefix = f"'{t_sheet}'!" if t_sheet != sheet else ""

        if is_at:
            return f"{prefix}{col_idx_to_letters(c_idx)}{cur_row}"
        if spec == "headers":
            return f"{prefix}{format_a1_range(c_idx, r0, c_idx, max(r0, data_top - 1))}"
        if spec == "totals" and tot_rows > 0:
            return f"{prefix}{format_a1_range(c_idx, data_bot + 1, c_idx, r1)}"
        if spec == "all":
            return f"{prefix}{format_a1_range(c_idx, r0, c_idx, r1)}"
        # Default `[Col]` or `[[#Data],[Col]]`
        return f"{prefix}{format_a1_range(c_idx, data_top, c_idx, data_bot)}"

    # Skip string literals while rewriting
    parts = re.split(r'("(?:""|[^"])*")', expr)
    for i in range(0, len(parts), 2):
        parts[i] = _STRUCT_REF_RE.sub(_repl, parts[i])
    return "".join(parts)


class WorkbookEvaluator:
    """Memoized, cycle-safe evaluator over raw OOXML values, formulas, structured tables, and dynamic arrays."""

    def __init__(
        self,
        raw_values: dict[str, dict[tuple[int, int], Any]],
        formulas_by_sheet: dict[str, dict[tuple[int, int], str]],
        defined_names: dict[tuple[str | None, str], str],
        date_system: str = "1900",
        native_tables_by_sheet: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.raw_values = raw_values
        self.formulas_by_sheet = formulas_by_sheet
        self.defined_names = defined_names
        self.date_system = date_system
        self._cache: dict[tuple[str, int, int], Any] = {}
        self._spill_cache: dict[tuple[str, int, int], Any] = {}
        self._visiting: set[tuple[str, int, int]] = set()
        self._sheet_lookup = {s.lower(): s for s in raw_values}
        for s in formulas_by_sheet:
            self._sheet_lookup.setdefault(s.lower(), s)

        self._tables_by_name: dict[str, dict[str, Any]] = {}
        self._tables_by_sheet: dict[str, list[dict[str, Any]]] = {}
        for sname, tlist in (native_tables_by_sheet or {}).items():
            for tb in tlist:
                b = parse_a1_range(tb.get("address") or "")
                if b is None:
                    continue
                cols = tb.get("columns") or []
                col_map = {str(cn).strip().lower(): b[0] + idx for idx, cn in enumerate(cols) if cn}
                entry = {
                    "sheet": sname,
                    "name": tb.get("name") or "",
                    "bounds": b,
                    "header_rows": int(tb.get("header_rows") or 1),
                    "totals_rows": int(tb.get("totals_rows") or 0),
                    "col_map": col_map,
                }
                if entry["name"]:
                    self._tables_by_name[entry["name"].lower()] = entry
                self._tables_by_sheet.setdefault(sname, []).append(entry)

    def _resolve_sheet(self, name: str) -> str:
        clean = name.strip()
        if clean.startswith("'") and clean.endswith("'"):
            clean = clean[1:-1].replace("''", "'")
        if clean in self.raw_values or clean in self.formulas_by_sheet:
            return clean
        low = clean.lower()
        if low in self._sheet_lookup:
            return self._sheet_lookup[low]
        raise _ExcelError("#REF!")

    def get_cell(self, sheet: str, col: int, row: int) -> Any:
        key = (sheet, col, row)
        if key in self._cache:
            val = self._cache[key]
            if isinstance(val, _ExcelError):
                raise val
            if isinstance(val, _UnsupportedFormula):
                raise val
            return val

        f_map = self.formulas_by_sheet.get(sheet)
        if f_map and (col, row) in f_map:
            if key in self._visiting:
                err = _ExcelError("#CIRCULAR!")
                self._cache[key] = err
                raise err
            if len(self._visiting) >= 64:
                cached_raw = (self.raw_values.get(sheet) or {}).get((col, row))
                if cached_raw is not None:
                    return cached_raw
                raise _UnsupportedFormula("max_depth")
            self._visiting.add(key)
            try:
                raw_expr = f_map[(col, row)]
                rewritten = _rewrite_structured_refs(
                    raw_expr,
                    sheet=sheet,
                    cur_col=col,
                    cur_row=row,
                    tables_by_name=self._tables_by_name,
                    tables_by_sheet=self._tables_by_sheet,
                )
                res = self.eval_formula(sheet, rewritten)
                self._cache[key] = res
                # Populate spill cells if formula evaluates to a 2D dynamic array
                if isinstance(res, list) and res and isinstance(res[0], list):
                    for dr, r_vals in enumerate(res):
                        for dc, val in enumerate(r_vals):
                            if dr == 0 and dc == 0:
                                continue
                            self._spill_cache[(sheet, col + dc, row + dr)] = val
                return res
            except RecursionError:
                exc = _UnsupportedFormula("recursion_limit")
                self._cache[key] = exc
                raise exc
            except (_ExcelError, _UnsupportedFormula) as exc:
                self._cache[key] = exc
                raise
            finally:
                self._visiting.discard(key)

        if key in self._spill_cache:
            val = self._spill_cache[key]
            self._cache[key] = val
            return val

        val = (self.raw_values.get(sheet) or {}).get((col, row))
        self._cache[key] = val
        return val

    def get_range_matrix(self, sheet: str, c0: int, r0: int, c1: int, r1: int) -> list[list[Any]]:
        if (c1 - c0 + 1) * (r1 - r0 + 1) > 100_000:
            raise _UnsupportedFormula("range_too_large")
        return [[self.get_cell(sheet, c, r) for c in range(c0, c1 + 1)] for r in range(r0, r1 + 1)]

    def eval_formula(self, sheet: str, expr: str) -> Any:
        tokens = _tokenize(expr)
        parser = _ExprParser(self, sheet, tokens)
        val = parser.parse_comparison()
        if parser.peek()[0] != "EOF":
            raise _UnsupportedFormula(f"trailing token {parser.peek()}")
        return val


class _ExprParser:
    def __init__(self, ev: WorkbookEvaluator, sheet: str, tokens: list[tuple[str, str]]) -> None:
        self.ev = ev
        self.sheet = sheet
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> tuple[str, str]:
        return self.tokens[self.pos]

    def consume(self) -> tuple[str, str]:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse_comparison(self) -> Any:
        left = self.parse_concat()
        while self.peek()[0] == "OP" and self.peek()[1] in ("=", "<>", "<", "<=", ">", ">="):
            op = self.consume()[1]
            right = self.parse_concat()
            if isinstance(left, list) and not isinstance(right, list):
                left = [
                    [self._compare(v, op, right) for v in row] if isinstance(row, list) else self._compare(row, op, right)
                    for row in left
                ]
            elif isinstance(right, list) and not isinstance(left, list):
                left = [
                    [self._compare(left, op, v) for v in row] if isinstance(row, list) else self._compare(left, op, row)
                    for row in right
                ]
            else:
                left = self._compare(left, op, right)
        return left

    def _compare(self, a: Any, op: str, b: Any) -> bool:
        if isinstance(a, str) and isinstance(b, str):
            la, lb = a.lower(), b.lower()
        elif a is None and b is None:
            la, lb = 0.0, 0.0
        elif isinstance(a, (int, float)) or isinstance(b, (int, float)):
            try:
                la, lb = _to_number(a), _to_number(b)
            except _ExcelError:
                la, lb = _to_str(a).lower(), _to_str(b).lower()
        else:
            la, lb = _to_str(a).lower(), _to_str(b).lower()
        if op == "=":
            return la == lb
        if op == "<>":
            return la != lb
        if op == "<":
            return la < lb
        if op == "<=":
            return la <= lb
        if op == ">":
            return la > lb
        return la >= lb

    def parse_concat(self) -> Any:
        left = self.parse_add()
        while self.peek() == ("OP", "&"):
            self.consume()
            right = self.parse_add()
            left = _to_str(left) + _to_str(right)
        return left

    def parse_add(self) -> Any:
        left = self.parse_mul()
        while self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
            op = self.consume()[1]
            right = self.parse_mul()
            ln, rn = _to_number(left), _to_number(right)
            left = (ln + rn) if op == "+" else (ln - rn)
        return left

    def parse_mul(self) -> Any:
        left = self.parse_pow()
        while self.peek()[0] == "OP" and self.peek()[1] in ("*", "/"):
            op = self.consume()[1]
            right = self.parse_pow()
            ln, rn = _to_number(left), _to_number(right)
            if op == "*":
                left = ln * rn
            else:
                if rn == 0.0:
                    raise _ExcelError("#DIV/0!")
                left = ln / rn
        return left

    def parse_pow(self) -> Any:
        base = self.parse_unary()
        if self.peek() == ("OP", "^"):
            self.consume()
            exp = self.parse_pow()
            return math.pow(_to_number(base), _to_number(exp))
        return base

    def parse_unary(self) -> Any:
        if self.peek() == ("OP", "+"):
            self.consume()
            return _to_number(self.parse_unary())
        if self.peek() == ("OP", "-"):
            self.consume()
            return -_to_number(self.parse_unary())
        val = self.parse_primary()
        while self.peek() == ("OP", "%"):
            self.consume()
            val = _to_number(val) / 100.0
        return val

    def parse_primary(self) -> Any:
        kind, val = self.peek()
        if kind == "NUMBER":
            self.consume()
            return float(val)
        if kind == "STRING":
            self.consume()
            return val[1:-1].replace('""', '"')
        if kind == "ERROR":
            self.consume()
            raise _ExcelError(val.upper())
        if kind == "OP" and val == "(":
            self.consume()
            inner = self.parse_comparison()
            if self.peek() != ("OP", ")"):
                raise _UnsupportedFormula("missing )")
            self.consume()
            return inner
        if kind == "SHEET_REF":
            self.consume()
            sh_part, ref_part = val.rsplit("!", 1)
            target_sheet = self.ev._resolve_sheet(sh_part)
            return self._resolve_ref_or_range(target_sheet, ref_part.replace("$", ""))
        if kind == "RANGE":
            self.consume()
            return self._resolve_ref_or_range(self.sheet, val.replace("$", ""))
        if kind == "CELL":
            self.consume()
            parsed = parse_a1_ref(val.replace("$", ""))
            if parsed is None:
                raise _ExcelError("#REF!")
            return self.ev.get_cell(self.sheet, parsed[0], parsed[1])
        if kind == "IDENT":
            self.consume()
            up = val.upper()
            if self.peek() == ("OP", "("):
                return self._parse_function_call(up)
            if up == "TRUE":
                return True
            if up == "FALSE":
                return False
            # Defined name lookup (sheet-scoped first, then workbook-scoped)
            dn_expr = self.ev.defined_names.get((self.sheet.lower(), up)) or self.ev.defined_names.get((None, up))
            if dn_expr is not None:
                return self.ev.eval_formula(self.sheet, dn_expr)
            raise _ExcelError("#NAME?")
        raise _UnsupportedFormula(f"unexpected token {(kind, val)}")

    def _resolve_ref_or_range(self, sheet: str, ref_clean: str) -> Any:
        if ":" in ref_clean:
            b = parse_a1_range(ref_clean)
            if b is None:
                raise _ExcelError("#REF!")
            return self.ev.get_range_matrix(sheet, b[0], b[1], b[2], b[3])
        p = parse_a1_ref(ref_clean)
        if p is None:
            raise _ExcelError("#REF!")
        return self.ev.get_cell(sheet, p[0], p[1])

    def _parse_raw_arg_tokens(self) -> list[list[tuple[str, str]]]:
        """Collect raw token slices per argument so short-circuit functions (IF/IFERROR) don't eagerly fail."""
        self.consume()  # '('
        raw_args: list[list[tuple[str, str]]] = []
        if self.peek() == ("OP", ")"):
            self.consume()
            return raw_args
        depth = 0
        cur: list[tuple[str, str]] = []
        while self.peek()[0] != "EOF":
            tok = self.consume()
            if tok == ("OP", "("):
                depth += 1
                cur.append(tok)
            elif tok == ("OP", ")"):
                if depth == 0:
                    raw_args.append(cur)
                    return raw_args
                depth -= 1
                cur.append(tok)
            elif tok == ("OP", ",") and depth == 0:
                raw_args.append(cur)
                cur = []
            else:
                cur.append(tok)
        raise _UnsupportedFormula("unclosed function call")

    def _eval_arg_tokens(self, toks: list[tuple[str, str]]) -> Any:
        if not toks:
            return None
        sub = _ExprParser(self.ev, self.sheet, [*toks, ("EOF", "")])
        return sub.parse_comparison()

    def _parse_function_call(self, fname: str) -> Any:
        raw_args = self._parse_raw_arg_tokens()

        # Short-circuiting logical/error functions
        if fname == "IF":
            if len(raw_args) < 2:
                raise _ExcelError("#VALUE!")
            cond = _to_bool(self._eval_arg_tokens(raw_args[0]))
            if cond:
                return self._eval_arg_tokens(raw_args[1])
            return self._eval_arg_tokens(raw_args[2]) if len(raw_args) >= 3 else False

        if fname == "IFS":
            if len(raw_args) < 2 or len(raw_args) % 2 != 0:
                raise _ExcelError("#VALUE!")
            for i in range(0, len(raw_args), 2):
                if _to_bool(self._eval_arg_tokens(raw_args[i])):
                    return self._eval_arg_tokens(raw_args[i + 1])
            raise _ExcelError("#N/A")

        if fname == "IFERROR":
            if len(raw_args) != 2:
                raise _ExcelError("#VALUE!")
            try:
                return self._eval_arg_tokens(raw_args[0])
            except _ExcelError:
                return self._eval_arg_tokens(raw_args[1])

        if fname == "IFNA":
            if len(raw_args) != 2:
                raise _ExcelError("#VALUE!")
            try:
                return self._eval_arg_tokens(raw_args[0])
            except _ExcelError as exc:
                if exc.code == "#N/A":
                    return self._eval_arg_tokens(raw_args[1])
                raise

        if fname == "ISERROR":
            try:
                self._eval_arg_tokens(raw_args[0])
                return False
            except _ExcelError:
                return True

        if fname == "ISNA":
            try:
                self._eval_arg_tokens(raw_args[0])
                return False
            except _ExcelError as exc:
                return exc.code == "#N/A"

        # Evaluate all arguments eagerly for standard functions
        args = [self._eval_arg_tokens(t) for t in raw_args]
        return self._dispatch_function(fname, args)

    def _dispatch_function(self, fn: str, args: list[Any]) -> Any:
        # --- Aggregation & Math ---
        if fn == "SUM":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            return sum(nums)
        if fn == "AVERAGE":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if not nums:
                raise _ExcelError("#DIV/0!")
            return sum(nums) / len(nums)
        if fn == "COUNT":
            return float(sum(1 for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)))
        if fn == "COUNTA":
            return float(sum(1 for x in _flatten(args) if x is not None and x != ""))
        if fn == "COUNTBLANK":
            return float(sum(1 for x in _flatten(args) if x is None or x == ""))
        if fn == "MIN":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            return min(nums) if nums else 0.0
        if fn == "MAX":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            return max(nums) if nums else 0.0
        if fn == "MEDIAN":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if not nums:
                raise _ExcelError("#NUM!")
            return float(statistics.median(nums))
        if fn == "PRODUCT":
            nums = [float(x) for x in _flatten(args) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            return math.prod(nums) if nums else 0.0
        if fn == "SUBTOTAL":
            code = int(_to_number(args[0])) % 100
            sub_args = args[1:]
            sub_map = {1: "AVERAGE", 2: "COUNT", 3: "COUNTA", 4: "MAX", 5: "MIN", 6: "PRODUCT", 9: "SUM"}
            if code in sub_map:
                return self._dispatch_function(sub_map[code], sub_args)
            raise _UnsupportedFormula(f"SUBTOTAL({code})")
        if fn == "SUMPRODUCT":
            vecs = [_flatten([a]) for a in args]
            if not vecs:
                return 0.0
            length = len(vecs[0])
            if any(len(v) != length for v in vecs):
                raise _ExcelError("#VALUE!")
            total = 0.0
            for i in range(length):
                prod = 1.0
                for v in vecs:
                    x = v[i]
                    prod *= float(x) if isinstance(x, (int, float)) else 0.0
                total += prod
            return total
        if fn == "SUMIF":
            crit_vals = _flatten([args[0]])
            crit = args[1]
            sum_vals = _flatten([args[2]]) if len(args) >= 3 else crit_vals
            return sum(
                float(sv)
                for cv, sv in zip(crit_vals, sum_vals)
                if _matches_criteria(cv, crit) and isinstance(sv, (int, float)) and not isinstance(sv, bool)
            )
        if fn == "SUMIFS":
            sum_vals = _flatten([args[0]])
            pairs = [(_flatten([args[i]]), args[i + 1]) for i in range(1, len(args) - 1, 2)]
            total = 0.0
            for idx, sv in enumerate(sum_vals):
                if all(idx < len(rv) and _matches_criteria(rv[idx], cr) for rv, cr in pairs):
                    if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                        total += float(sv)
            return total
        if fn == "COUNTIF":
            return float(sum(1 for cv in _flatten([args[0]]) if _matches_criteria(cv, args[1])))
        if fn == "COUNTIFS":
            pairs = [(_flatten([args[i]]), args[i + 1]) for i in range(0, len(args) - 1, 2)]
            n = len(pairs[0][0]) if pairs else 0
            return float(sum(1 for idx in range(n) if all(idx < len(rv) and _matches_criteria(rv[idx], cr) for rv, cr in pairs)))
        if fn == "AVERAGEIF":
            crit_vals = _flatten([args[0]])
            crit = args[1]
            avg_vals = _flatten([args[2]]) if len(args) >= 3 else crit_vals
            matched = [
                float(sv)
                for cv, sv in zip(crit_vals, avg_vals)
                if _matches_criteria(cv, crit) and isinstance(sv, (int, float)) and not isinstance(sv, bool)
            ]
            if not matched:
                raise _ExcelError("#DIV/0!")
            return sum(matched) / len(matched)
        if fn == "AVERAGEIFS":
            avg_vals = _flatten([args[0]])
            pairs = [(_flatten([args[i]]), args[i + 1]) for i in range(1, len(args) - 1, 2)]
            matched = [
                float(sv)
                for idx, sv in enumerate(avg_vals)
                if all(idx < len(rv) and _matches_criteria(rv[idx], cr) for rv, cr in pairs)
                and isinstance(sv, (int, float))
                and not isinstance(sv, bool)
            ]
            if not matched:
                raise _ExcelError("#DIV/0!")
            return sum(matched) / len(matched)

        if fn == "ABS":
            return abs(_to_number(args[0]))
        if fn == "INT":
            return float(math.floor(_to_number(args[0])))
        if fn == "ROUND":
            return round(_to_number(args[0]), int(_to_number(args[1])))
        if fn == "ROUNDUP":
            val, dig = _to_number(args[0]), int(_to_number(args[1]))
            factor = 10.0**dig
            return (math.ceil(val * factor) if val >= 0 else math.floor(val * factor)) / factor
        if fn == "ROUNDDOWN":
            val, dig = _to_number(args[0]), int(_to_number(args[1]))
            factor = 10.0**dig
            return (math.floor(val * factor) if val >= 0 else math.ceil(val * factor)) / factor
        if fn == "MOD":
            d = _to_number(args[1])
            if d == 0.0:
                raise _ExcelError("#DIV/0!")
            return _to_number(args[0]) % d
        if fn == "POWER":
            return math.pow(_to_number(args[0]), _to_number(args[1]))
        if fn == "SQRT":
            v = _to_number(args[0])
            if v < 0:
                raise _ExcelError("#NUM!")
            return math.sqrt(v)
        if fn == "SIGN":
            v = _to_number(args[0])
            return 1.0 if v > 0 else (-1.0 if v < 0 else 0.0)

        # --- Logical ---
        if fn == "AND":
            vals = [x for x in _flatten(args) if isinstance(x, (bool, int, float))]
            return all(_to_bool(x) for x in vals) if vals else True
        if fn == "OR":
            vals = [x for x in _flatten(args) if isinstance(x, (bool, int, float))]
            return any(_to_bool(x) for x in vals) if vals else False
        if fn == "NOT":
            return not _to_bool(args[0])
        if fn == "XOR":
            vals = [_to_bool(x) for x in _flatten(args) if isinstance(x, (bool, int, float))]
            return sum(1 for x in vals if x) % 2 == 1
        if fn == "TRUE":
            return True
        if fn == "FALSE":
            return False
        if fn == "ISBLANK":
            return args[0] is None or args[0] == ""
        if fn == "ISNUMBER":
            return isinstance(args[0], (int, float)) and not isinstance(args[0], bool)
        if fn == "ISTEXT":
            return isinstance(args[0], str)

        # --- Lookup ---
        if fn == "VLOOKUP":
            needle, tbl, col_idx = args[0], args[1], int(_to_number(args[2]))
            approx = _to_bool(args[3]) if len(args) >= 4 else True
            if not isinstance(tbl, list) or col_idx < 1:
                raise _ExcelError("#VALUE!")
            if approx:
                best = None
                for row in tbl:
                    if isinstance(row, list) and row and row[0] is not None:
                        try:
                            if _to_number(row[0]) <= _to_number(needle):
                                best = row
                        except _ExcelError:
                            if _to_str(row[0]).lower() <= _to_str(needle).lower():
                                best = row
                if best is not None and col_idx <= len(best):
                    return best[col_idx - 1]
            else:
                for row in tbl:
                    if isinstance(row, list) and row and _matches_criteria(row[0], needle):
                        if col_idx <= len(row):
                            return row[col_idx - 1]
            raise _ExcelError("#N/A")

        if fn == "HLOOKUP":
            needle, tbl, row_idx = args[0], args[1], int(_to_number(args[2]))
            approx = _to_bool(args[3]) if len(args) >= 4 else True
            if not isinstance(tbl, list) or not tbl or row_idx < 1 or row_idx > len(tbl):
                raise _ExcelError("#REF!")
            header = tbl[0]
            for c_i, hval in enumerate(header):
                if not approx and _matches_criteria(hval, needle):
                    return tbl[row_idx - 1][c_i]
            raise _ExcelError("#N/A")

        if fn == "XLOOKUP":
            needle = args[0]
            lookup_vec = _flatten([args[1]])
            return_vec = _flatten([args[2]])
            not_found = args[3] if len(args) >= 4 else None
            for idx, lv in enumerate(lookup_vec):
                if _matches_criteria(lv, needle) and idx < len(return_vec):
                    return return_vec[idx]
            if len(args) >= 4:
                return not_found
            raise _ExcelError("#N/A")

        if fn == "INDEX":
            arr = args[0]
            r_num = int(_to_number(args[1])) if len(args) >= 2 and args[1] is not None else 1
            c_num = int(_to_number(args[2])) if len(args) >= 3 and args[2] is not None else 1
            if not isinstance(arr, list) or not arr:
                raise _ExcelError("#REF!")
            if len(arr) == 1 and len(args) == 2:
                # 1-row horizontal vector indexed by single arg
                if 1 <= r_num <= len(arr[0]):
                    return arr[0][r_num - 1]
                raise _ExcelError("#REF!")
            if 1 <= r_num <= len(arr) and 1 <= c_num <= len(arr[r_num - 1]):
                return arr[r_num - 1][c_num - 1]
            raise _ExcelError("#REF!")

        if fn == "MATCH":
            needle = args[0]
            vec = _flatten([args[1]])
            match_type = int(_to_number(args[2])) if len(args) >= 3 else 1
            if match_type == 0:
                for idx, v in enumerate(vec, start=1):
                    if _matches_criteria(v, needle):
                        return float(idx)
                raise _ExcelError("#N/A")
            raise _UnsupportedFormula(f"MATCH(type={match_type})")

        if fn == "CHOOSE":
            idx = int(_to_number(args[0]))
            if 1 <= idx < len(args):
                return args[idx]
            raise _ExcelError("#VALUE!")

        if fn == "ROWS":
            return float(len(args[0])) if isinstance(args[0], list) else 1.0
        if fn == "COLUMNS":
            return float(len(args[0][0])) if isinstance(args[0], list) and args[0] and isinstance(args[0][0], list) else 1.0

        # --- Dynamic Array Functions (Spill) ---
        if fn == "TRANSPOSE":
            mat = args[0]
            if not isinstance(mat, list) or not mat:
                return [[mat]]
            rows = [r if isinstance(r, list) else [r] for r in mat]
            ncols = max(len(r) for r in rows)
            return [[rows[r][c] if c < len(rows[r]) else None for r in range(len(rows))] for c in range(ncols)]

        if fn == "UNIQUE":
            mat = args[0]
            if not isinstance(mat, list) or not mat:
                return [[mat]]
            rows = [r if isinstance(r, list) else [r] for r in mat]
            seen_keys: set[tuple[Any, ...]] = set()
            out_rows: list[list[Any]] = []
            for r in rows:
                key = tuple(_to_str(x).lower() if isinstance(x, str) else x for x in r)
                if key not in seen_keys:
                    seen_keys.add(key)
                    out_rows.append(list(r))
            return out_rows

        if fn == "SORT":
            mat = args[0]
            sort_idx = max(1, int(_to_number(args[1]))) - 1 if len(args) >= 2 and args[1] is not None else 0
            sort_order = int(_to_number(args[2])) if len(args) >= 3 and args[2] is not None else 1
            if not isinstance(mat, list) or not mat:
                return [[mat]]
            rows = [list(r) if isinstance(r, list) else [r] for r in mat]

            def _sort_key(row: list[Any]) -> tuple[int, Any]:
                v = row[sort_idx] if sort_idx < len(row) else None
                if v is None or v == "":
                    return (2, "")
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return (0, float(v))
                return (1, _to_str(v).lower())

            return sorted(rows, key=_sort_key, reverse=(sort_order < 0))

        if fn == "FILTER":
            mat = args[0]
            inc = args[1]
            if_empty = args[2] if len(args) >= 3 else None
            if not isinstance(mat, list) or not mat:
                raise _ExcelError("#VALUE!")
            rows = [list(r) if isinstance(r, list) else [r] for r in mat]
            flags = [_to_bool(x) for x in _flatten([inc])]
            kept = [r for r, ok in zip(rows, flags) if ok]
            if not kept:
                if len(args) >= 3:
                    return if_empty
                raise _ExcelError("#CALC!")
            return kept

        if fn == "SEQUENCE":
            r_cnt = max(1, int(_to_number(args[0])))
            c_cnt = max(1, int(_to_number(args[1]))) if len(args) >= 2 and args[1] is not None else 1
            start = _to_number(args[2]) if len(args) >= 3 and args[2] is not None else 1.0
            step = _to_number(args[3]) if len(args) >= 4 and args[3] is not None else 1.0
            if r_cnt * c_cnt > 10_000:
                raise _UnsupportedFormula("sequence_too_large")
            val = start
            mat_out: list[list[float]] = []
            for _ in range(r_cnt):
                row_out: list[float] = []
                for _ in range(c_cnt):
                    row_out.append(val)
                    val += step
                mat_out.append(row_out)
            return mat_out

        # --- Text ---
        if fn in ("CONCAT", "CONCATENATE"):
            return "".join(_to_str(x) for x in _flatten(args))
        if fn == "TEXTJOIN":
            delim = _to_str(args[0])
            ignore_empty = _to_bool(args[1])
            vals = [_to_str(x) for x in _flatten(args[2:])]
            if ignore_empty:
                vals = [v for v in vals if v != ""]
            return delim.join(vals)
        if fn == "LEFT":
            s = _to_str(args[0])
            n = int(_to_number(args[1])) if len(args) >= 2 else 1
            return s[: max(0, n)]
        if fn == "RIGHT":
            s = _to_str(args[0])
            n = int(_to_number(args[1])) if len(args) >= 2 else 1
            return s[-n:] if n > 0 else ""
        if fn == "MID":
            s = _to_str(args[0])
            start = max(1, int(_to_number(args[1]))) - 1
            length = max(0, int(_to_number(args[2])))
            return s[start : start + length]
        if fn == "LEN":
            return float(len(_to_str(args[0])))
        if fn == "TRIM":
            return re.sub(r"\s+", " ", _to_str(args[0])).strip()
        if fn == "LOWER":
            return _to_str(args[0]).lower()
        if fn == "UPPER":
            return _to_str(args[0]).upper()
        if fn == "PROPER":
            return _to_str(args[0]).title()
        if fn == "SUBSTITUTE":
            s, old, new = _to_str(args[0]), _to_str(args[1]), _to_str(args[2])
            return s.replace(old, new)
        if fn == "FIND":
            idx = _to_str(args[1]).find(_to_str(args[0]), max(0, int(_to_number(args[2])) - 1) if len(args) >= 3 else 0)
            if idx < 0:
                raise _ExcelError("#VALUE!")
            return float(idx + 1)
        if fn == "SEARCH":
            idx = _to_str(args[1]).lower().find(
                _to_str(args[0]).lower(),
                max(0, int(_to_number(args[2])) - 1) if len(args) >= 3 else 0,
            )
            if idx < 0:
                raise _ExcelError("#VALUE!")
            return float(idx + 1)
        if fn == "VALUE":
            return _to_number(args[0])

        # --- Date & Financial ---
        if fn == "DATE":
            d = _dt.date(int(_to_number(args[0])), int(_to_number(args[1])), int(_to_number(args[2])))
            return float(_date_to_excel_serial(d, self.ev.date_system))
        if fn == "YEAR":
            return float(_excel_serial_to_date(_to_number(args[0]), self.ev.date_system).year)
        if fn == "MONTH":
            return float(_excel_serial_to_date(_to_number(args[0]), self.ev.date_system).month)
        if fn == "DAY":
            return float(_excel_serial_to_date(_to_number(args[0]), self.ev.date_system).day)
        if fn == "DAYS":
            return _to_number(args[0]) - _to_number(args[1])
        if fn == "EOMONTH":
            d = _excel_serial_to_date(_to_number(args[0]), self.ev.date_system)
            m_add = int(_to_number(args[1]))
            total_m = d.year * 12 + (d.month - 1) + m_add
            y, m = divmod(total_m, 12)
            m += 1
            last_day = calendar.monthrange(y, m)[1]
            return float(_date_to_excel_serial(_dt.date(y, m, last_day), self.ev.date_system))
        if fn == "NPV":
            rate = _to_number(args[0])
            cfs = [float(x) for x in _flatten(args[1:]) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            return sum(cf / ((1.0 + rate) ** (i + 1)) for i, cf in enumerate(cfs))
        if fn == "IRR":
            cfs = [float(x) for x in _flatten([args[0]]) if isinstance(x, (int, float)) and not isinstance(x, bool)]
            guess = _to_number(args[1]) if len(args) >= 2 else 0.1
            r = guess
            for _ in range(100):
                f = sum(cf / ((1.0 + r) ** i) for i, cf in enumerate(cfs))
                df = sum(-i * cf / ((1.0 + r) ** (i + 1)) for i, cf in enumerate(cfs) if i > 0)
                if abs(df) < 1e-12:
                    break
                nxt = r - f / df
                if abs(nxt - r) < 1e-9:
                    return nxt
                r = nxt
            raise _ExcelError("#NUM!")

        raise _UnsupportedFormula(fn)


# ---------------------------------------------------------------------------
# Public Entry Point: Load Workbook Values & Audit Formula Records
# ---------------------------------------------------------------------------


def _load_shared_strings(zin: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zin.namelist():
        return []
    root = ET.fromstring(zin.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")) for si in root.findall(f"{{{_SS_NS}}}si")]


def _load_raw_workbook_values(zin: zipfile.ZipFile) -> tuple[dict[str, dict[tuple[int, int], Any]], str]:
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {}, "1900"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    wb_pr = wb_root.find(f"{{{_SS_NS}}}workbookPr")
    date_system = "1904" if (wb_pr is not None and wb_pr.attrib.get("date1904") in ("1", "true")) else "1900"

    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    shared_strings = _load_shared_strings(zin)
    raw_values: dict[str, dict[tuple[int, int], Any]] = {}

    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        ws_path = rid_to_path.get(rid, "")
        if not sname or ws_path not in names:
            continue

        cells_map: dict[tuple[int, int], Any] = {}
        try:
            ws_root = ET.fromstring(zin.read(ws_path))
        except Exception:
            raw_values[sname] = cells_map
            continue

        sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
        if sd is not None:
            for cell in sd.iter(f"{{{_SS_NS}}}c"):
                parsed = parse_a1_ref(cell.attrib.get("r") or "")
                if parsed is None:
                    continue
                ctype = cell.attrib.get("t") or ""
                if ctype == "s":
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    if v_el is not None and (v_el.text or "").isdigit():
                        si = int(v_el.text)
                        cells_map[parsed] = shared_strings[si] if si < len(shared_strings) else ""
                elif ctype == "inlineStr":
                    is_el = cell.find(f"{{{_SS_NS}}}is")
                    cells_map[parsed] = "".join(t.text or "" for t in is_el.iter(f"{{{_SS_NS}}}t")) if is_el is not None else ""
                elif ctype == "b":
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    cells_map[parsed] = (v_el.text or "").strip() in ("1", "true", "TRUE") if v_el is not None else False
                elif ctype == "str":
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    cells_map[parsed] = v_el.text if v_el is not None else ""
                elif ctype == "e":
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    cells_map[parsed] = (v_el.text or "#ERROR!").strip() if v_el is not None else "#ERROR!"
                else:
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    if v_el is not None and v_el.text is not None and v_el.text.strip():
                        try:
                            cells_map[parsed] = float(v_el.text)
                        except ValueError:
                            cells_map[parsed] = v_el.text
        raw_values[sname] = cells_map
    return raw_values, date_system


def _format_computed(val: Any) -> Any:
    if isinstance(val, bool) or val is None:
        return val
    if isinstance(val, float):
        if val.is_integer():
            return int(val)
        return round(val, 10)
    return val


def _values_match(cached_raw: str, computed: Any) -> bool:
    if isinstance(computed, bool):
        return cached_raw.strip().lower() in (("1", "true") if computed else ("0", "false"))
    if isinstance(computed, (int, float)):
        try:
            c_num = float(cached_raw)
            return math.isclose(c_num, float(computed), rel_tol=1e-6, abs_tol=1e-6)
        except ValueError:
            return False
    return cached_raw.strip() == _to_str(computed).strip()


def recalculate_and_audit_formulas(
    zin: zipfile.ZipFile,
    formula_data: dict[str, Any],
    *,
    native_tables_by_sheet: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, int]:
    """Mutate `formula_data['by_sheet']` records in-place with `computed_value` and `recalc_status`."""
    by_sheet: dict[str, list[dict[str, Any]]] = formula_data.get("by_sheet") or {}
    if not by_sheet:
        return {
            "recalculated_count": 0,
            "match_count": 0,
            "stale_cache_count": 0,
            "filled_missing_cache_count": 0,
            "recalc_error_count": 0,
            "unsupported_count": 0,
        }

    raw_values, date_system = _load_raw_workbook_values(zin)
    formulas_index: dict[str, dict[tuple[int, int], str]] = {}
    for sname, recs in by_sheet.items():
        f_map: dict[tuple[int, int], str] = {}
        for rec in recs:
            p = parse_a1_ref(rec.get("cell") or "")
            if p is not None and rec.get("formula"):
                f_map[p] = rec["formula"]
        formulas_index[sname] = f_map

    dn_index: dict[tuple[str | None, str], str] = {}
    for dn in formula_data.get("defined_names") or []:
        scope = dn["sheet"].lower() if dn.get("sheet") else None
        dn_index[(scope, dn["name"].upper())] = dn["expression"]

    evaluator = WorkbookEvaluator(
        raw_values,
        formulas_index,
        dn_index,
        date_system=date_system,
        native_tables_by_sheet=native_tables_by_sheet,
    )

    counts = {
        "recalculated_count": 0,
        "match_count": 0,
        "stale_cache_count": 0,
        "filled_missing_cache_count": 0,
        "recalc_error_count": 0,
        "unsupported_count": 0,
    }

    for sname, recs in by_sheet.items():
        for rec in recs:
            p = parse_a1_ref(rec.get("cell") or "")
            if p is None:
                continue
            try:
                computed = evaluator.get_cell(sname, p[0], p[1])
                if isinstance(computed, list) and computed and isinstance(computed[0], list):
                    rec["spill_values"] = [[_format_computed(v) for v in row] for row in computed[:50]]
                    top_left = computed[0][0] if computed[0] else None
                    fmt_val = _format_computed(top_left)
                    compare_target = top_left
                else:
                    fmt_val = _format_computed(computed)
                    compare_target = computed
                rec["computed_value"] = fmt_val
                counts["recalculated_count"] += 1
                cached = rec.get("cached_value")
                if cached is None:
                    rec["recalc_status"] = "filled_missing_cache"
                    counts["filled_missing_cache_count"] += 1
                elif _values_match(str(cached), compare_target):
                    rec["recalc_status"] = "match"
                    counts["match_count"] += 1
                else:
                    rec["recalc_status"] = "stale_cache"
                    counts["stale_cache_count"] += 1
            except _ExcelError as exc:
                rec["computed_value"] = exc.code
                rec["recalc_status"] = "error"
                rec.setdefault("error", exc.code)
                counts["recalc_error_count"] += 1
            except _UnsupportedFormula:
                rec["recalc_status"] = "unsupported"
                counts["unsupported_count"] += 1

    formula_data.setdefault("summary", {}).update(counts)
    return counts
