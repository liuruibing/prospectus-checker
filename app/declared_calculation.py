"""Execute rule-declared arithmetic using independently verified inputs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


class CalculationError(ValueError):
    """A declared calculation cannot be performed reliably."""


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise CalculationError("数值缺失")
    text = str(value).strip().replace(",", "")
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise CalculationError("数值格式无效") from exc
    if not result.is_finite():
        raise CalculationError("数值必须有限")
    return result / Decimal(100) if percent else result


def execute_calculation(expression: dict[str, Any], inputs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Evaluate a constrained expression tree and report its verified inputs.

    Input entries contain value and nonempty evidence. Rules select operators
    and inputs; the executor does not infer missing values or business scope.
    """
    used: dict[str, dict[str, Any]] = {}

    def evaluate(node: Any, depth: int = 0) -> Decimal:
        if depth > 24 or not isinstance(node, dict):
            raise CalculationError("计算表达式无效")
        operation = node.get("operation")
        if operation == "input":
            key = node.get("name")
            if not isinstance(key, str) or key not in inputs:
                raise CalculationError(f"缺少计算依据：{key}")
            item = inputs[key]
            if not isinstance(item, dict) or not item.get("evidence"):
                raise CalculationError(f"计算依据未核验：{key}")
            result = _decimal(item.get("value"))
            used[key] = item
            return result
        if operation == "constant":
            return _decimal(node.get("value"))
        if operation == "round":
            digits = node.get("digits")
            if isinstance(digits, bool) or not isinstance(digits, int) or not 0 <= digits <= 12:
                raise CalculationError("舍入位数无效")
            return evaluate(node.get("value"), depth + 1).quantize(
                Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP,
            )
        arguments = node.get("args")
        if not isinstance(arguments, list) or not arguments or len(arguments) > 100:
            raise CalculationError("计算参数无效")
        values = [evaluate(argument, depth + 1) for argument in arguments]
        if operation == "add":
            return sum(values, Decimal(0))
        if operation == "multiply":
            result = Decimal(1)
            for value in values:
                result *= value
            return result
        if operation == "divide" and len(values) == 2:
            if values[1] == 0:
                raise CalculationError("除数为零")
            return values[0] / values[1]
        if operation == "subtract" and len(values) == 2:
            return values[0] - values[1]
        raise CalculationError("不支持的计算操作")

    try:
        result = evaluate(expression)
        return {"status": "CALCULATED", "value": str(result), "inputs": used}
    except (CalculationError, InvalidOperation, ArithmeticError) as exc:
        return {"status": "UNRESOLVED", "reason": str(exc), "inputs": used}
