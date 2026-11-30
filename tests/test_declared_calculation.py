from app.declared_calculation import execute_calculation


def input_node(name):
    return {"operation": "input", "name": name}


def fact(value):
    return {"value": value, "evidence": [{"page": 1}]}


def test_declared_percentage_sum_and_evidence():
    expression = {"operation": "add", "args": [input_node("a"), input_node("b"), input_node("c")]}
    result = execute_calculation(expression, {"a": fact("0.27%"), "b": fact("0.05%"), "c": fact("0.25%")})
    assert result["status"] == "CALCULATED"
    assert result["value"] == "0.0057"
    assert set(result["inputs"]) == {"a", "b", "c"}


def test_annualization_and_excel_rounding():
    expression = {
        "operation": "round", "digits": 4,
        "value": {"operation": "multiply", "args": [
            {"operation": "divide", "args": [input_node("fee"), input_node("assets")]},
            {"operation": "divide", "args": [input_node("year_days"), input_node("days")]},
        ]},
    }
    result = execute_calculation(expression, {
        "fee": fact("1"), "assets": fact("4000"), "year_days": fact(366), "days": fact(183),
    })
    assert result["value"] == "0.0005"


def test_missing_unverified_and_zero_inputs_are_not_computed():
    expression = {"operation": "divide", "args": [input_node("a"), input_node("b")]}
    for inputs in ({"a": fact(1)}, {"a": fact(1), "b": {"value": 2}}, {"a": fact(1), "b": fact(0)}):
        assert execute_calculation(expression, inputs)["status"] == "UNRESOLVED"
