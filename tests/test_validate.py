from __future__ import annotations

from valxel_estate_mapper.models import Evidence, Route, UnitFacts
from valxel_estate_mapper.validate import normalize_route, validate

CODE = {
    "svc/handlers.go": 'package svc\n\nfunc init() {\n\tr.HandleFunc("/cart", viewCart)\n\tr.HandleFunc("/cart/empty", empty)\n}\n'
}
FACTS = UnitFacts(
    routes=[
        Route(method="ANY", path="/cart", framework="go-http", evidence=Evidence(path="svc/handlers.go", line=4)),
        Route(method="ANY", path="/cart/empty", framework="go-http", evidence=Evidence(path="svc/handlers.go", line=5)),
    ]
)


def good() -> dict:
    return {
        "responsibilities": [
            {
                "text": "Serves the cart pages.",
                "evidence": [{"path": "svc/handlers.go", "line": 4, "quote": 'r.HandleFunc("/cart"'}],
            }
        ],
        "endpoints": [
            {"method": "GET", "path": "/cart", "purpose": "view", "evidence": {"path": "svc/handlers.go", "line": 4}},
            {
                "method": "POST",
                "path": "/cart/empty",
                "purpose": "empty",
                "evidence": {"path": "svc/handlers.go", "line": 5},
            },
        ],
        "domain_terms": ["cart"],
    }


def test_a_good_extract_passes():
    extract, errors = validate(good(), CODE, FACTS)
    assert errors == [] and extract is not None
    assert extract.domain_terms == ["cart"]


def test_quote_may_sit_a_few_lines_away_but_not_further():
    data = good()
    data["responsibilities"][0]["evidence"][0]["line"] = 6
    assert validate(data, CODE, FACTS)[1] == []
    data["responsibilities"][0]["evidence"][0]["quote"] = "func main()"
    _, errors = validate(data, CODE, FACTS)
    assert errors and "quote" in errors[0]


def test_evidence_must_point_into_the_unit():
    data = good()
    data["endpoints"][0]["evidence"] = {"path": "other.go", "line": 1}
    data["endpoints"][1]["evidence"] = {"path": "svc/handlers.go", "line": 99}
    errors = validate(data, CODE, FACTS)[1]
    assert any("not a file in this unit" in e for e in errors)
    assert any("has 6 lines" in e for e in errors)


def test_missing_and_invented_routes_are_caught():
    data = good()
    data["endpoints"] = data["endpoints"][:1] + [
        {"method": "GET", "path": "/checkout", "purpose": "x", "evidence": {"path": "svc/handlers.go", "line": 4}}
    ]
    errors = validate(data, CODE, FACTS)[1]
    assert any("missing" in e and "/cart/empty" in e for e in errors)
    assert any("/checkout does not appear" in e for e in errors)


def test_composed_routes_pass_when_each_segment_is_in_the_code():
    code = {"A.java": '@RequestMapping("/api/orders")\nclass A {\n  @PutMapping("/x") void x(){}\n}\n'}
    facts = UnitFacts(
        routes=[Route(method="PUT", path="/api/orders/x", framework="spring", evidence=Evidence(path="A.java", line=3))]
    )
    data = {
        "endpoints": [
            {"method": "PUT", "path": "/api/orders/x", "purpose": "x", "evidence": {"path": "A.java", "line": 3}}
        ]
    }
    assert validate(data, code, facts)[1] == []


def test_schema_and_empty_answers_fail():
    assert validate(None, CODE, FACTS) == (None, ["no record was returned"])
    extract, errors = validate({"responsibilities": [{"text": "x", "evidence": []}]}, CODE, FACTS)
    assert extract is None and errors[0].startswith("schema")


def test_route_normalization():
    assert normalize_route("/a/:id/") == normalize_route("/a/{id}") == normalize_route("/a/<int:id>") == "/a/{param}"
    assert normalize_route("/") == "/"
    assert normalize_route("/a?b=1") == "/a"
