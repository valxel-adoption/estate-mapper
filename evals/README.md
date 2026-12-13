# Eval set

Labelled units that score how well a prompt and model version record code. Each case in `cases/`
holds a unit's files and the record a correct answer contains:

| Field | Matched by |
| --- | --- |
| `endpoints` | Method and route, with path parameters compared as `{param}` |
| `outbound_calls` | Kind (`http`, `grpc`, `topic`, `table`, `procedure`) and target |
| `decisions`, `risks` | The file and a quote from the line; a claim matches when its evidence is within 3 lines |
| `capabilities` | Name; a predicted name matches when it shares at least half the label's words |

`status: proposed` means an agent drafted the labels; a person changes it to `confirmed` after
checking them. Only confirmed cases gate a prompt change (`--confirmed-only`).

```bash
valxel-recover eval                    # stub client: parser facts only, a baseline
valxel-recover eval --live             # through the LLM gateway, with VALXEL_RECOVER_MAP_MODEL
valxel-recover eval --live --confirmed-only --min-recall 0.8 --min-precision 0.8   # the gate
```

The stub baseline finds endpoints and most calls (they come from the parsers) and no decisions or
risks (only a model finds those), so its scores there are 0 by design.

Cases from owners' corrections are added with `valxel-recover feedback export-evals`.

## In CI

`.github/workflows/evals.yml` runs on every pull request that changes what the model is asked
(`PROMPT_VERSION`, `extract.py`), how its answer is checked (`validate.py`, `review.py`), or the cases.
It checks every case is well formed, then, when the repository has `VALXEL_LLM_GATEWAY_URL` and
`VALXEL_LLM_GATEWAY_API_KEY` as secrets, runs the confirmed cases through the gateway and fails below
0.8 recall or precision. Until a case is confirmed, the live job passes with a notice.

## What the cases cover

| Case | Language and framework | What it checks |
| --- | --- | --- |
| `java-claims` | Java, Spring | REST routes, an HTTP call, a Kafka topic, rules |
| `javaee-trading` | Java EE | A message-driven bean's queue, an `@EJB` local reference that isn't an HTTP call |
| `csharp-orders` | C#, ASP.NET | Routes, HttpClient, SQL tables, a stored procedure |
| `go-shipping` | Go | net/http routes and an outbound call |
| `python-pricing` | Python, FastAPI | Routes and an outbound call |
| `django-catalog` | Python, Django | `urls.py` routes with methods from the view's decorators, a model's `db_table` |
| `ts-cart` | TypeScript, Express | Routes and an outbound call |
| `plsql-billing` | PL/SQL | Tables and a procedure call |
| `tsql-fulfilment` | T-SQL | Schema-qualified tables (`Sales.Orders`) and an `EXEC` |

The parser-only run (`valxel-recover eval`, no model) misses some of these today, and those misses
are the parser work to do: Django methods and `db_table`, the MDB's queue and the `@EJB` reference,
and T-SQL schema names.
