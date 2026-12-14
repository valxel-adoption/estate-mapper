"""C#/.NET and PL/SQL/T-SQL: the parsers, .NET config and projects, and procedure calls across repos."""

from __future__ import annotations

from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import Evidence, RepoScope
from valxel_estate_mapper.parsers import config_facts, facts_for, is_config_file
from valxel_estate_mapper.parsers.endpoints import ado_endpoint
from valxel_estate_mapper.store import InMemoryStore

from .conftest import make_repo

EV = Evidence(path="f", line=1)

CONTROLLER = """using Microsoft.AspNetCore.Mvc;
[ApiController]
[Route("api/[controller]")]
public class OrdersController : ControllerBase {
    [HttpGet("{id:int}")]
    public async Task<IActionResult> Get(int id) {
        var charge = await _http.GetAsync($"https://payments.example.com/v1/charges/{id}");
        var stock = await _http.GetFromJsonAsync<Stock>("api/stock/" + id);
        var key = _config["Services:Inventory"];
        using var cmd = new SqlCommand("pkg_orders.place", conn) { CommandType = CommandType.StoredProcedure };
        var rows = await conn.QueryAsync<Order>("SELECT * FROM dbo.Orders o JOIN Customers c ON c.Id = o.CustomerId");
        await conn.ExecuteAsync("usp_ship_order", new { id }, commandType: CommandType.StoredProcedure);
        await _producer.ProduceAsync("order-placed", msg);
        return Ok();
    }
    [HttpPost] public IActionResult Create() => Ok();
    [HttpDelete("/admin/orders/{id}")] public IActionResult Purge(int id) => Ok();
}
[ServiceContract] public interface IOrderService { [OperationContract] void Place(); }
public class GreeterService : Greeter.GreeterBase {
    public override Task<HelloReply> SayHello(HelloRequest r, ServerCallContext c) => null;
}
public class LedgerServiceClient : System.ServiceModel.ClientBase<ILedgerService>, ILedgerService {}
[Table("order_lines")] public class OrderLine {}
public class OrdersDb : DbContext { public DbSet<Order> Orders { get; set; } }
"""

PROGRAM = """var app = WebApplication.Create(args);
var v2 = app.MapGroup("/api/v2");
v2.MapGet("/items/{id}", (int id) => id);
app.MapPost("/health", () => "ok");
var greeter = new Greeter.GreeterClient(channel);
consumer.Subscribe("payments");
var sender = serviceBus.CreateSender("shipments");
"""

PACKAGE = """CREATE OR REPLACE PACKAGE app.pkg_orders AS
  PROCEDURE place(p_id IN NUMBER);
  FUNCTION total(p_id NUMBER) RETURN NUMBER;
END pkg_orders;
/
CREATE OR REPLACE PACKAGE BODY app.pkg_orders AS
  PROCEDURE place(p_id IN NUMBER) IS
    l_json  json_object_t;
    l_count NUMBER := 0;
  BEGIN
    -- UPDATE in_a_comment SET x = 1
    SELECT COUNT(*) INTO l_count FROM orders o JOIN customers c ON c.id = o.cust_id WHERE o.id = p_id;
    UPDATE orders SET status = 'PLACED' WHERE id = p_id;
    INSERT INTO app.order_audit (id, at) VALUES (p_id, SYSDATE);
    pkg_billing.charge(p_id, EXTRACT(YEAR FROM SYSDATE));
    l_json.put('id', p_id);
    DBMS_OUTPUT.put_line('done FROM not_a_table');
    INSERT INTO remote_orders@ledger_link VALUES (p_id);
    l_count := UTL_HTTP.request('https://rates.example.com/v1/fx');
    DBMS_AQ.enqueue(queue_name => 'ORDER_EVENTS', enqueue_options => o, message_properties => m, payload => p,
                    msgid => id);
    SELECT * FROM orders WHERE id = p_id FOR UPDATE;
  END place;
  FUNCTION total(p_id NUMBER) RETURN NUMBER IS BEGIN RETURN 0; END;
END pkg_orders;
/
CREATE OR REPLACE TRIGGER trg_orders_aud AFTER INSERT OR UPDATE OR DELETE ON shipments FOR EACH ROW
BEGIN NULL; END;
/
"""

TSQL = """CREATE PROCEDURE dbo.usp_ship_order @id INT AS
BEGIN
  WITH recent AS (SELECT * FROM dbo.Shipments) SELECT * FROM recent;
  EXEC dbo.usp_notify @id;
  EXEC sp_executesql N'SELECT 1 FROM hidden';
  SELECT * FROM LEDGERSRV.Ledger.dbo.Entries;
END
"""


def test_csharp_facts():
    f = facts_for("src/Orders.Api/OrdersController.cs", "csharp", CONTROLLER.encode())
    f.extend(facts_for("src/Orders.Api/Program.cs", "csharp", PROGRAM.encode()))
    assert {(r.method, r.path) for r in f.routes} == {
        ("GET", "/api/orders/{param}"),
        ("POST", "/api/orders"),
        ("DELETE", "/admin/orders/{param}"),
        ("GET", "/api/v2/items/{param}"),
        ("POST", "/health"),
    }
    assert {(c.kind, c.target) for c in f.clients} == {
        ("http", "https://payments.example.com/v1/charges/{param}"),
        ("http", "/api/stock/{param}"),
        ("procedure", "pkg_orders.place"),
        ("procedure", "usp_ship_order"),
        ("soap", "LedgerService"),
        ("grpc", "Greeter"),
    }
    assert {e.table for e in f.entities} == {"orders", "customers", "order_lines"}
    assert {(t.name, t.direction, t.system) for t in f.topics} == {
        ("order-placed", "produce", "kafka"),
        ("payments", "consume", "kafka"),
        ("shipments", "produce", "azure-servicebus"),
    }
    assert [(g.service, g.methods) for g in f.grpc_services] == [("Greeter", ["SayHello"])]
    assert [(s.name, s.operations) for s in f.soap_services] == [("OrderService", ["Place"])]
    assert [k.key for k in f.config_keys] == ["Services:Inventory"]


def test_plsql_facts():
    f = facts_for("db/pkg_orders.pkb", "sql", PACKAGE.encode())
    assert [p.name for p in f.procedures] == ["app.pkg_orders.place", "app.pkg_orders.total"]
    assert {e.table for e in f.entities} == {"shipments", "orders", "customers", "order_audit"}
    assert {(c.kind, c.target) for c in f.clients} == {
        ("procedure", "pkg_billing.charge"),
        ("http", "https://rates.example.com/v1/fx"),
    }  # not l_json.put (a local), DBMS_OUTPUT (built in), or anything in a comment or string
    assert [(u.system, u.kind) for u in f.sdk_uses] == [("dblink:ledger_link", "database")]
    assert [(t.name, t.direction, t.system) for t in f.topics] == [("ORDER_EVENTS", "produce", "oracle-aq")]
    shipments = next(e for e in f.entities if e.table == "shipments")
    assert shipments.evidence.quote.startswith("CREATE OR REPLACE TRIGGER")  # the trigger names it


def test_tsql_facts():
    f = facts_for("db/usp_ship_order.sql", "sql", TSQL.encode())
    assert [p.name for p in f.procedures] == ["dbo.usp_ship_order"]
    assert {e.table for e in f.entities} == {"shipments"}  # not the CTE "recent", not the hidden string
    assert [(c.kind, c.target) for c in f.clients] == [("procedure", "dbo.usp_notify")]
    assert [u.system for u in f.sdk_uses] == ["dblink:ledgersrv"]  # a four-part name on a linked server


def test_java_procedure_calls():
    f = facts_for(
        "Dao.java",
        "java",
        b"""@Entity @NamedStoredProcedureQuery(name = "t", procedureName = "pkg_orders.total") class Order {}
interface Repo { @Procedure(procedureName = "pkg_orders.place") void place(Long id); }
class Dao { void m() throws Exception {
    var cs = conn.prepareCall("{call pkg_billing.charge(?, ?)}");
    new SimpleJdbcCall(ds).withCatalogName("pkg_ship").withProcedureName("dispatch").execute(in);
}}""",
    )
    assert [c.target for c in f.clients if c.kind == "procedure"] == [
        "pkg_orders.total",
        "pkg_orders.place",
        "pkg_billing.charge",
        "pkg_ship.dispatch",
    ]


def test_ado_connection_strings():
    def ep(v, provider=None):
        e = ado_endpoint("k", v, EV, provider=provider)
        return e and (e.system, e.host, e.port, e.name)

    assert ep("Server=tcp:orders-db.corp.example.com,1433;Initial Catalog=Orders;User Id=a;Password=b") == (
        "sqlserver",
        "orders-db.corp.example.com",
        1433,
        "Orders",
    )
    assert ep(
        "Data Source=(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=ora01.corp)(PORT=1521))"
        "(CONNECT_DATA=(SERVICE_NAME=LEDGER)));User Id=a"
    ) == ("oracle", "ora01.corp", 1521, "LEDGER")
    assert ep("Data Source=ora02.corp:1521/BILLING;User Id=x") == ("oracle", "ora02.corp", 1521, "BILLING")
    assert ep("Host=pg1.corp;Database=inv;Username=x") == ("postgresql", "pg1.corp", None, "inv")
    assert ep("Server=sqlprod01\\OLTP;Database=Claims;Integrated Security=true") == (
        "sqlserver",
        "sqlprod01",
        None,
        "Claims",
    )
    assert ep("Server=(localdb)\\mssqllocaldb;Database=x") is None
    assert ep("Data Source=LEDGERTNS;User Id=x", provider="Oracle.ManagedDataAccess.Client") is None  # a TNS alias
    assert "Password" not in str(ado_endpoint("k", "Server=db.corp;Password=hunter2", EV))


def test_dotnet_config_files():
    assert is_config_file("src/Api/appsettings.json") and is_config_file("Web.config")
    assert not is_config_file("src/Api/appsettings.Development.json")
    f = config_facts(
        "src/Api/appsettings.json",
        b"""{"ConnectionStrings": {"Orders": "Server=orders-db.corp.example.com;Database=Orders;Password=x"},
            "Services": {"Payments": "https://payments.example.com/v1"}, "Logging": {"LogLevel": {"Default": "Info"}}}""",
    )
    assert {(e.key, e.kind, e.host) for e in f.config_endpoints} == {
        ("ConnectionStrings:Orders", "database", "orders-db.corp.example.com"),
        ("Services:Payments", "http", "payments.example.com"),
    }
    f = config_facts(
        "Web.config",
        b"""<?xml version="1.0"?><configuration>
<connectionStrings><add name="Ledger" connectionString="Data Source=ora02.corp:1521/LEDGER;Password=y"
  providerName="Oracle.ManagedDataAccess.Client"/></connectionStrings>
<appSettings><add key="RatesUrl" value="https://rates.example.com/fx"/><add key="PageSize" value="20"/></appSettings>
<system.serviceModel>
  <client><endpoint address="http://claims.corp.example.com/ClaimService.svc" contract="Claims.IClaimService"
    name="ClaimEndpoint"/></client>
  <services><service name="Me"><endpoint address="http://me.corp.example.com/x" contract="IMe"/></service></services>
</system.serviceModel></configuration>""",
    )
    assert {(e.key, e.kind, e.system, e.host) for e in f.config_endpoints} == {
        ("Ledger", "database", "oracle", "ora02.corp"),
        ("RatesUrl", "http", None, "rates.example.com"),
        ("ClaimEndpoint", "soap", None, "claims.corp.example.com"),
    }  # not the service's own endpoint


ORDERS = {
    "Orders.sln": "",
    "src/Orders.Api/Orders.Api.csproj": """<Project Sdk="Microsoft.NET.Sdk.Web"><ItemGroup>
<ProjectReference Include="..\\Orders.Domain\\Orders.Domain.csproj" /></ItemGroup></Project>""",
    "src/Orders.Api/OrdersController.cs": CONTROLLER,
    "src/Orders.Domain/Orders.Domain.csproj": '<Project Sdk="Microsoft.NET.Sdk"></Project>',
    "src/Orders.Domain/Order.cs": "namespace Orders.Domain; public class Order { public int Id { get; set; } }\n",
    "tests/Orders.Api.Tests/Orders.Api.Tests.csproj": """<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>
<PackageReference Include="xunit" Version="2.9.0" /></ItemGroup></Project>""",
    "tests/Orders.Api.Tests/OrdersTests.cs": "public class OrdersTests {}\n",
}

DATABASE = {
    "Dockerfile": "FROM oracle\n",
    "packages/pkg_orders.pkb": PACKAGE,
    "procs/usp_ship_order.sql": TSQL,
    "scripts/deploy.sh": "sqlplus @install\n",
}

BILLING = {
    "pom.xml": "<project><groupId>com.acme</groupId><artifactId>billing</artifactId></project>\n",
    "src/main/java/com/acme/billing/Dao.java": """package com.acme.billing;
class Dao { void m() throws Exception { conn.prepareCall("{call app.pkg_orders.total(?)}"); } }
""",
}


def test_dotnet_and_database_repos_join_on_procedures(tmp_path):
    repos = {
        name: make_repo(tmp_path, name, files)
        for name, files in (("orders", ORDERS), ("db", DATABASE), ("billing", BILLING))
    }
    store = InMemoryStore()
    job = Runner(store, StubClient()).run(new_job([RepoScope(repo=str(p)) for p in repos.values()]))
    assert job.error is None, job.error
    assert job.counts.files["unread code .sh"] == 1

    inv = next(i for i in store.inventories(job.job_id) if i.repo == "orders")
    roles = {c.name: c.role for c in inv.components}
    assert roles == {"Orders.Api": "service", "Orders.Domain": "library", "Orders.Api.Tests": "test"}

    g = store.get_estate()
    procedure_edges = {(e.source, e.target, e.detail) for e in g.edges if e.kind.value == "procedure"}
    assert procedure_edges == {
        ("orders/Orders.Api", "db/db", "pkg_orders.place"),
        ("orders/Orders.Api", "db/db", "usp_ship_order"),
        ("billing/billing", "db/db", "app.pkg_orders.total"),
    }
    module_edges = {(e.source, e.target) for e in g.edges if e.kind.value == "module"}
    assert ("orders/Orders.Api", "orders/Orders.Domain") in module_edges
    unresolved = {e.detail for e in g.unresolved_calls if e.kind.value == "procedure"}
    assert unresolved == {"pkg_billing.charge", "dbo.usp_notify"}  # not in the estate yet
