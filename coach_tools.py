"""Tools the coach can call to read the logs and do arithmetic.

The live block (`brief.py`) shows only today, yesterday and a 7-day average.
These tools let the coach look further back on its own: daily food totals
for any range, a food found by name, body readings, lifts and events, plus a
calculator so sums and averages come from code rather than the model.

Every tool only reads. Saving stays with the memory step after the reply.
Results are compact JSON; long lists are cut and say so.
"""

from __future__ import annotations

import ast
import json
import math
import operator
from collections import defaultdict
from datetime import date as date_cls, timedelta
from typing import Any, Callable

import ledger

Row = dict[str, Any]

MAX_FOOD_DAYS = 120
MAX_ITEM_DAYS = 14
MAX_ROWS = 200


def _schema(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


_DATE = {"type": "string", "description": "YYYY-MM-DD"}

SCHEMAS: list[dict] = [
    _schema(
        "food_days",
        "Calories and protein for each day in a date range, from the food log, with the average, "
        f"lowest and highest day. Up to {MAX_FOOD_DAYS} days; with items=true, up to {MAX_ITEM_DAYS} "
        "days and every logged item is listed. A day with basis 'none' has nothing logged; a "
        "'running' total was never closed and is left out of the average.",
        {
            "start": _DATE,
            "end": {**_DATE, "description": "YYYY-MM-DD, inclusive. Defaults to today."},
            "items": {"type": "boolean", "description": "List each logged item too."},
        },
        ["start"],
    ),
    _schema(
        "find_food",
        "Logged food items whose name contains all the given words, newest first, with how often "
        "and how much was logged.",
        {"query": {"type": "string"}, "start": _DATE, "end": _DATE},
        ["query"],
    ),
    _schema(
        "metric_history",
        "Readings of one body metric (weight, belly, waist, chest, ...) over a range, with weekly "
        "averages, change, lowest, highest and the trend in units per week. An unknown metric "
        "returns the list of logged metrics.",
        {
            "metric": {"type": "string"},
            "start": _DATE,
            "end": _DATE,
            "include_nonstandard": {
                "type": "boolean",
                "description": "Also include readings taken under other conditions (gym scale, after a workout).",
            },
        },
        ["metric"],
    ),
    _schema(
        "lift_history",
        "Logged sets for one exercise over a range, with load, reps, volume and estimated one-rep "
        "max per session, and the best set. A name that matches several exercises, or none, "
        "returns the logged exercise names.",
        {"exercise": {"type": "string"}, "start": _DATE, "end": _DATE},
        ["exercise"],
    ),
    _schema(
        "events",
        "Dated events (milestones, decisions, injuries, moves), optionally filtered by kind or words.",
        {"start": _DATE, "end": _DATE, "kind": {"type": "string"}, "query": {"type": "string"}},
    ),
    _schema(
        "calculate",
        "Evaluate arithmetic exactly: + - * / // % **, parentheses, lists, and the functions "
        "sum, min, max, abs, round, sqrt, mean. Example: mean([2078, 2410, 1950]) or 1950 * 7 - 12800.",
        {"expression": {"type": "string"}},
        ["expression"],
    ),
]


class ToolError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Arguments.


def _date(args: dict, key: str, default: str | None = None) -> str | None:
    value = args.get(key)
    if value in (None, ""):
        return default
    try:
        return date_cls.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ToolError(f"{key} must be a date as YYYY-MM-DD, got {value!r}") from None


def _range(args: dict, today: str, *, default_days: int | None = None) -> tuple[str | None, str]:
    end = _date(args, "end", today)
    default_start = None
    if default_days:
        default_start = (date_cls.fromisoformat(end) - timedelta(days=default_days - 1)).isoformat()
    start = _date(args, "start", default_start)
    if start and start > end:
        raise ToolError("start is after end")
    return start, end


def _within(row: Row, start: str | None, end: str) -> bool:
    return (start is None or row["date"] >= start) and row["date"] <= end


def _words(text: str) -> list[str]:
    return [w for w in " ".join(str(text).lower().split()).split(" ") if w]


def _weekday(iso: str) -> str:
    return date_cls.fromisoformat(iso).strftime("%a")


def _r(value: float | None, digits: int = 1) -> float | int | None:
    if value is None:
        return None
    value = round(float(value), digits)
    return int(value) if value.is_integer() else value


# ---------------------------------------------------------------------------
# Food.


def food_days(slug: str, args: dict, today: str) -> dict:
    start, end = _range(args, today, default_days=7)
    first, last = date_cls.fromisoformat(start), date_cls.fromisoformat(end)
    span = (last - first).days + 1
    with_items = bool(args.get("items"))
    limit = MAX_ITEM_DAYS if with_items else MAX_FOOD_DAYS
    if span > limit:
        raise ToolError(f"at most {limit} days per call{' with items' if with_items else ''}; split the range")
    rows = ledger.read_log(slug, ledger.FOOD)
    days = []
    for offset in range(span):
        day = (first + timedelta(days=offset)).isoformat()
        totals = ledger.day_totals(rows, day)
        basis = totals["basis"]
        if basis == "reported" and not totals["final"]:
            basis = "running"
        entry: dict[str, Any] = {"date": day, "weekday": _weekday(day), "basis": basis}
        if basis != "none":
            entry.update(kcal=_r(totals["kcal"], 0), protein=_r(totals["protein"]))
        if totals["items"]:
            entry["items_count"] = totals["items"]
        reported = next((r for r in rows if r["date"] == day and r["kind"] == "day_total"), None)
        if reported and reported.get("note"):
            entry["note"] = reported["note"]
        if with_items:
            entry["items"] = [
                {k: v for k, v in (
                    ("id", r.get("id")), ("time", r.get("time")), ("name", r.get("name")),
                    ("qty", r.get("qty")), ("kcal", r.get("kcal")), ("protein", r.get("protein")),
                    ("note", r.get("note")),
                ) if v not in (None, "")}
                for r in sorted(ledger.day_items(rows, day), key=lambda r: r.get("time") or "")
            ]
        days.append(entry)
    average = ledger.intake_average(rows, start=start, end=end)
    counted = [d for d in days if d["basis"] in ("items", "reported", "reported+items") and d.get("kcal") is not None]
    summary: dict[str, Any] = {
        "days_in_range": span,
        "days_counted": average["days_logged"],
        "days_missing_or_running": average["days_missing"],
        "average_kcal": average["kcal"],
        "average_protein": average["protein"],
    }
    if counted:
        low = min(counted, key=lambda d: d["kcal"])
        high = max(counted, key=lambda d: d["kcal"])
        summary["lowest_day"] = {"date": low["date"], "kcal": low["kcal"]}
        summary["highest_day"] = {"date": high["date"], "kcal": high["kcal"]}
        summary["total_kcal"] = _r(sum(d["kcal"] for d in counted), 0)
    return {"start": start, "end": end, "days": days, "summary": summary,
            "note": "Only what was logged; a low day may be incomplete logging."}


def find_food(slug: str, args: dict, today: str) -> dict:
    words = _words(args.get("query") or "")
    if not words:
        raise ToolError("query is empty")
    start, end = _range(args, today)
    hits = [
        r for r in ledger.read_log(slug, ledger.FOOD)
        if r["kind"] == "item" and _within(r, start, end)
        and all(w in " ".join(_words(f"{r.get('name', '')} {r.get('qty', '')}")) for w in words)
    ]
    hits.sort(key=lambda r: (r["date"], r.get("time") or ""), reverse=True)
    shown = [
        {k: v for k, v in (
            ("date", r["date"]), ("time", r.get("time")), ("id", r.get("id")), ("name", r.get("name")),
            ("qty", r.get("qty")), ("kcal", r.get("kcal")), ("protein", r.get("protein")),
        ) if v not in (None, "")}
        for r in hits[:MAX_ROWS]
    ]
    result: dict[str, Any] = {
        "query": " ".join(words),
        "matches": len(hits),
        "days": len({r["date"] for r in hits}),
        "total_kcal": _r(sum(r.get("kcal") or 0 for r in hits), 0),
        "total_protein": _r(sum(r.get("protein") or 0 for r in hits)),
        "items": shown,
    }
    if len(hits) > MAX_ROWS:
        result["cut"] = f"showing the newest {MAX_ROWS} of {len(hits)}"
    return result


# ---------------------------------------------------------------------------
# Body metrics.


def _slope_per_week(points: list[tuple[str, float]]) -> float | None:
    if len(points) < 3:
        return None
    base = date_cls.fromisoformat(points[0][0])
    xs = [(date_cls.fromisoformat(d) - base).days for d, _ in points]
    ys = [v for _, v in points]
    if max(xs) - min(xs) < 7:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom * 7


def metric_history(slug: str, args: dict, today: str) -> dict:
    rows = ledger.read_log(slug, ledger.METRICS)
    wanted = " ".join(_words(args.get("metric") or ""))
    known = sorted({r["metric"] for r in rows})
    if wanted not in known:
        close = [m for m in known if wanted and (wanted in m or m in wanted)]
        if len(close) != 1:
            return {"error": f"no metric named {wanted!r}", "logged_metrics": known}
        wanted = close[0]
    start, end = _range(args, today)
    nonstandard = bool(args.get("include_nonstandard"))
    picked = sorted(
        (r for r in rows if r["metric"] == wanted and _within(r, start, end) and (nonstandard or not r.get("cond"))),
        key=lambda r: r["date"],
    )
    readings = [
        {k: v for k, v in (
            ("date", r["date"]), ("value", r["value"]), ("unit", r.get("unit")),
            ("cond", r.get("cond")), ("note", r.get("note")),
        ) if v not in (None, "")}
        for r in picked
    ]
    result: dict[str, Any] = {"metric": wanted, "start": start, "end": end, "readings_count": len(readings)}
    if len(readings) > MAX_ROWS:
        result["cut"] = f"showing the newest {MAX_ROWS} of {len(readings)} readings; weekly averages cover all"
    result["readings"] = readings[-MAX_ROWS:]
    standard = [(r["date"], float(r["value"])) for r in picked if not r.get("cond")]
    if standard:
        values = [v for _, v in standard]
        weeks: dict[str, list[float]] = defaultdict(list)
        for d, v in standard:
            day = date_cls.fromisoformat(d)
            weeks[(day - timedelta(days=day.weekday())).isoformat()].append(v)
        result["summary"] = {
            "first": {"date": standard[0][0], "value": standard[0][1]},
            "last": {"date": standard[-1][0], "value": standard[-1][1]},
            "change": _r(standard[-1][1] - standard[0][1], 2),
            "lowest": _r(min(values), 2),
            "highest": _r(max(values), 2),
            "mean": _r(sum(values) / len(values), 2),
            "trend_per_week": _r(_slope_per_week(standard), 2),
        }
        result["weekly_averages"] = [
            {"week_of": w, "mean": _r(sum(v) / len(v), 2), "readings": len(v)} for w, v in sorted(weeks.items())
        ]
    return result


# ---------------------------------------------------------------------------
# Lifts.


def _e1rm(load: float, reps: int) -> float:
    """Epley estimate; a single is the load itself."""
    return load if reps <= 1 else load * (1 + reps / 30)


def lift_history(slug: str, args: dict, today: str) -> dict:
    rows = ledger.read_log(slug, ledger.LIFTS)
    wanted = " ".join(_words(args.get("exercise") or ""))
    known = sorted({r["exercise"] for r in rows})
    if wanted not in known:
        words = _words(wanted)
        close = [e for e in known if words and all(w in e for w in words)]
        if len(close) != 1:
            return {"error": f"no single exercise matches {wanted!r}", "matches": close, "logged_exercises": known}
        wanted = close[0]
    start, end = _range(args, today)
    picked = [r for r in ledger.lift_history(rows, wanted) if _within(r, start, end)]
    sets = []
    for r in picked:
        reps = [int(x) for x in r.get("reps") or []]
        entry: dict[str, Any] = {"date": r["date"], "load": r.get("load"), "unit": r.get("unit"), "reps": reps}
        if r.get("load") is not None and reps:
            entry["volume"] = _r(r["load"] * sum(reps))
            entry["e1rm"] = _r(_e1rm(r["load"], max(reps)))
        if r.get("note"):
            entry["note"] = r["note"]
        sets.append(entry)
    result: dict[str, Any] = {"exercise": wanted, "start": start, "end": end,
                              "sessions": len({s["date"] for s in sets})}
    if len(sets) > MAX_ROWS:
        result["cut"] = f"showing the newest {MAX_ROWS} of {len(sets)} entries"
    result["sets"] = sets[-MAX_ROWS:]
    best = ledger.best_set(picked, wanted)
    if best:
        result["heaviest"] = {"date": best["date"], "load": best["load"], "reps": max(best["reps"])}
    rated = [s for s in sets if "e1rm" in s]
    if rated:
        top = max(rated, key=lambda s: s["e1rm"])
        result["best_e1rm"] = {"date": top["date"], "load": top["load"], "reps": max(top["reps"]), "e1rm": top["e1rm"]}
    return result


# ---------------------------------------------------------------------------
# Events.


def events(slug: str, args: dict, today: str) -> dict:
    start, end = _range(args, today)
    kind = " ".join(_words(args.get("kind") or ""))
    words = _words(args.get("query") or "")
    hits = [
        r for r in ledger.read_log(slug, ledger.EVENTS)
        if _within(r, start, end)
        and (not kind or r.get("kind") == kind)
        and all(w in r.get("text", "").lower() for w in words)
    ]
    hits.sort(key=lambda r: r["date"], reverse=True)
    result: dict[str, Any] = {
        "count": len(hits),
        "events": [{"date": r["date"], "kind": r.get("kind"), "text": r.get("text")} for r in hits[:MAX_ROWS]],
    }
    if not hits:
        result["logged_kinds"] = sorted({r.get("kind") for r in ledger.read_log(slug, ledger.EVENTS)})
    return result


# ---------------------------------------------------------------------------
# Calculator.

_BINARY: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNARY: dict[type, Callable[[Any], Any]] = {ast.USub: operator.neg, ast.UAdd: operator.pos}


def _mean(values: list[float]) -> float:
    values = list(values)
    if not values:
        raise ToolError("mean of an empty list")
    return sum(values) / len(values)


_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "sum": sum, "min": min, "max": max, "abs": abs, "round": round, "sqrt": math.sqrt, "mean": _mean,
}


def _eval(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Tuple):
        # "2,100 + 50" parses as a tuple: almost always a thousands separator.
        raise ToolError("commas only inside [lists]; write numbers without thousands separators")
    if isinstance(node, ast.List):
        if len(node.elts) > 1000:
            raise ToolError("list too long")
        return [_eval(e) for e in node.elts]
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
            raise ToolError("exponent too large")
        return _BINARY[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand))
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS
        and not node.keywords
    ):
        return _FUNCTIONS[node.func.id](*[_eval(a) for a in node.args])
    raise ToolError(f"not allowed in an expression: {ast.unparse(node)}")


def calculate(slug: str, args: dict, today: str) -> dict:
    expression = str(args.get("expression") or "")
    if not expression.strip():
        raise ToolError("expression is empty")
    if len(expression) > 4000:
        raise ToolError("expression too long")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError:
        raise ToolError("could not parse the expression; use plain numbers without thousands separators") from None
    try:
        value = _eval(tree)
    except ZeroDivisionError:
        raise ToolError("division by zero") from None
    except (TypeError, OverflowError) as exc:
        raise ToolError(str(exc)) from None
    if isinstance(value, float):
        value = round(value, 6)
        if value.is_integer():
            value = int(value)
    return {"expression": expression.strip(), "result": value}


# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Callable[[str, dict, str], dict]] = {
    "food_days": food_days,
    "find_food": find_food,
    "metric_history": metric_history,
    "lift_history": lift_history,
    "events": events,
    "calculate": calculate,
}


def run(slug: str, name: str, arguments: str | dict | None, *, today: str | None = None) -> str:
    """Run one tool call and return its result as JSON text (errors included)."""
    today = today or ledger.today_iso()
    handler = _HANDLERS.get(name)
    if handler is None:
        result: dict = {"error": f"unknown tool {name!r}"}
    else:
        try:
            if isinstance(arguments, dict):
                args = arguments
            else:
                args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ToolError("arguments must be a JSON object")
            result = handler(slug, args, today)
        except json.JSONDecodeError:
            result = {"error": "arguments are not valid JSON"}
        except ToolError as exc:
            result = {"error": str(exc)}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
