from __future__ import annotations

from valxel_estate_mapper.parsers import facts_for
from valxel_estate_mapper.parsers.common import contract_facts, is_contract_file
from valxel_estate_mapper.parsers.sql import created_tables, tables_in


def routes(f):
    return {(r.method, r.path) for r in f.routes}


def test_java_spring_jaxrs_kafka_feign_jpa_grpc():
    src = b"""
@RestController
@RequestMapping("/api/orders")
public class OrderController {
  @Value("${orders.limit:10}") int limit;
  @GetMapping("/{id}") public Order get(String id){ return rest.getForObject("http://payments/charges/{id}", Order.class); }
  @PostMapping public Order create(){ kafkaTemplate.send("orders.created", o); return o; }
  @RequestMapping(value="/x", method=RequestMethod.PUT) void x(){}
  @KafkaListener(topics = {"a.b", "c"}) void on(String m){}
}
@FeignClient(name="inventory") interface Inv { @GetMapping("/stock/{sku}") int stock(String sku); }
@Entity @Table(name="orders") class Order {}
class CartImpl extends CartServiceGrpc.CartServiceImplBase { public void addItem(){} }
@Path("/users") class U { @GET @Path("/{id}") public String g(){ return ""; } }
class W { void w(){ PaymentServiceGrpc.newBlockingStub(ch); } }
"""
    f = facts_for("A.java", "java", src)
    assert routes(f) == {
        ("GET", "/api/orders/{param}"),
        ("POST", "/api/orders"),
        ("PUT", "/api/orders/x"),
        ("GET", "/users/{param}"),
    }
    # A Feign interface's mappings are calls it makes, not routes it serves.
    assert ("GET", "/stock/{param}") not in routes(f)
    assert {(c.kind, c.target) for c in f.clients} >= {
        ("http", "http://payments/charges/{param}"),
        ("feign", "inventory"),
        ("http", "/stock/{param}"),
        ("grpc", "PaymentService"),
    }
    assert {(t.name, t.direction) for t in f.topics} == {
        ("orders.created", "produce"),
        ("a.b", "consume"),
        ("c", "consume"),
    }
    assert [(e.name, e.table) for e in f.entities] == [("Order", "orders")]
    assert [(g.service, g.methods) for g in f.grpc_services] == [("CartService", ["addItem"])]
    assert [k.key for k in f.config_keys] == ["orders.limit"]


def test_evidence_points_at_the_line():
    src = b'class A {\n  @GetMapping("/a")\n  String a(){return "";}\n}\n'
    f = facts_for("A.java", "java", b"@RestController\n" + src)
    assert f.routes[0].evidence.line == 3
    assert f.routes[0].evidence.quote == '@GetMapping("/a")'


def test_typescript_express_nest_axios_grpc_kafka_env():
    src = b"""
app.get('/api/x/:id', h);
router.post("/orders", create);
@Controller('cats') export class C { @Get(':id') find() { return this.http.get(`${base}/items/${id}`); } @Post() make(){} }
server.addService(shopProto.CurrencyService.service, {getSupportedCurrencies});
const c = new shopProto.PaymentService(addr, creds);
await producer.send({ topic: 'orders', messages: [] });
await consumer.subscribe({ topics: ['a','b'] });
const port = process.env.PORT;
const r = await axios.post('https://api.stripe.com/v1/charges', body);
fetch('/api/cart');
cache.get('key');
"""
    f = facts_for("a.ts", "typescript", src)
    assert routes(f) == {("GET", "/api/x/:id"), ("POST", "/orders"), ("GET", "/cats/:id"), ("POST", "/cats")}
    assert {(c.kind, c.target) for c in f.clients} == {
        ("http", "{param}/items/{param}"),
        ("grpc", "PaymentService"),
        ("http", "https://api.stripe.com/v1/charges"),
        ("http", "/api/cart"),
    }
    assert [g.service for g in f.grpc_services] == ["CurrencyService"]
    assert {(t.name, t.direction) for t in f.topics} == {("orders", "produce"), ("a", "consume"), ("b", "consume")}
    assert [k.key for k in f.config_keys] == ["PORT"]


def test_javascript_uses_the_tsx_grammar():
    f = facts_for("server.js", "javascript", b"const el = <div/>;\napp.get('/health', (req, res) => res.send('ok'));\n")
    assert routes(f) == {("GET", "/health")}


def test_python_fastapi_flask_django_sqlalchemy_grpc_kafka_celery():
    src = b"""
@app.route("/x", methods=["POST"])
def f(): return requests.get(f"{BASE}/items/{id}")
@router.get("/orders/{order_id}")
async def g(order_id: int): ...
@shared_task
def send_email(): ...
class Order(Base):
    __tablename__ = "orders"
class Customer(models.Model):
    pass
urlpatterns = [path("orders/<int:pk>/", views.detail)]
stub = demo_pb2_grpc.ProductCatalogServiceStub(channel)
x = os.environ.get("DB_URL"); y = os.environ["SECRET_KEY"]
class RecommendationService(demo_pb2_grpc.RecommendationServiceServicer):
    def ListRecommendations(self, req, ctx): ...
producer.send("events", b"x")
consumer.subscribe(["t1", "t2"])
d.get("x")
"""
    f = facts_for("a.py", "python", src)
    assert routes(f) == {("POST", "/x"), ("GET", "/orders/{param}"), ("ANY", "/orders/{param}/")}
    assert {(c.kind, c.target) for c in f.clients} == {
        ("http", "{param}/items/{param}"),
        ("grpc", "ProductCatalogService"),
    }
    assert {(g.service, tuple(g.methods)) for g in f.grpc_services} == {
        ("RecommendationService", ("ListRecommendations",))
    }
    assert {(t.name, t.direction, t.system) for t in f.topics} == {
        ("send_email", "consume", "celery"),
        ("events", "produce", "kafka"),
        ("t1", "consume", "kafka"),
        ("t2", "consume", "kafka"),
    }
    assert {(e.name, e.table) for e in f.entities} == {("Order", "orders"), ("Customer", "customer")}
    assert {k.key for k in f.config_keys} == {"DB_URL", "SECRET_KEY"}


def test_go_routes_grpc_clients_sql_kafka_env():
    src = b"""package main
func main(){
 r.HandleFunc(baseUrl+"/cart", h).Methods(http.MethodGet, http.MethodHead)
 http.HandleFunc("/healthz", hz)
 g.POST("/orders/:id", create)
 pb.RegisterCheckoutServiceServer(srv, svc)
 c := pb.NewPaymentServiceClient(conn)
 w := &kafka.Writer{Topic: "orders"}
 rd := kafka.NewReader(kafka.ReaderConfig{Topic: "payments", GroupID: "g"})
 rows, _ := db.Query("SELECT id FROM orders o JOIN items i ON o.id=i.oid")
 resp, _ := http.Get("http://inventory:8080/stock")
 req, _ := http.NewRequest("POST", "https://api.x.com/v1/charge", body)
 port := os.Getenv("PORT")
}
func (Order) TableName() string { return "orders_v2" }
"""
    f = facts_for("a.go", "go", src)
    assert routes(f) == {("GET", "/cart"), ("HEAD", "/cart"), ("ANY", "/healthz"), ("POST", "/orders/:id")}
    assert [g.service for g in f.grpc_services] == ["CheckoutService"]
    assert {(c.kind, c.target, c.method) for c in f.clients} == {
        ("grpc", "PaymentService", None),
        ("http", "http://inventory:8080/stock", "GET"),
        ("http", "https://api.x.com/v1/charge", "POST"),
    }
    assert {(t.name, t.direction) for t in f.topics} == {("orders", "produce"), ("payments", "consume")}
    assert {e.table for e in f.entities} == {"orders", "items", "orders_v2"}
    assert [k.key for k in f.config_keys] == ["PORT"]


def test_unknown_language_and_broken_source_yield_no_facts():
    assert facts_for("a.rb", "ruby", b"get '/x'").is_empty()
    assert facts_for("a.go", "go", b"\x00\xff not go at all {{{").routes == []


def test_proto_openapi_and_sql_contracts():
    proto = b'syntax = "proto3";\nservice Cart {\n  rpc Add(A) returns (B);\n  rpc Get(A) returns (B);\n}\nservice Pay {\n  rpc Charge(A) returns (B);\n}\n'
    f = contract_facts("api/cart.proto", proto)
    assert [(g.service, g.methods, g.evidence.line) for g in f.grpc_services] == [
        ("Cart", ["Add", "Get"], 2),
        ("Pay", ["Charge"], 6),
    ]
    openapi = b"openapi: 3.0.0\nservers:\n  - url: https://api.acme.com/v1\npaths:\n  /orders/{id}:\n    get:\n      operationId: getOrder\n    delete: {}\n"
    f = contract_facts("api/openapi.yaml", openapi)
    assert {(r.method, r.path, r.handler) for r in f.routes} == {
        ("GET", "/v1/orders/{param}", "getOrder"),
        ("DELETE", "/v1/orders/{param}", None),
    }
    assert contract_facts("api/other.yaml", b"name: not openapi\n").is_empty()
    f = contract_facts(
        "db/V1__init.sql", b"-- init\nCREATE TABLE IF NOT EXISTS `orders` (id int);\ncreate table items(id int);\n"
    )
    assert [(e.table, e.evidence.line) for e in f.entities] == [("orders", 2), ("items", 3)]
    assert is_contract_file("x/openapi.json") and is_contract_file("a.proto") and not is_contract_file("a.go")


def test_sql_table_extraction():
    assert tables_in("SELECT a FROM orders o LEFT JOIN customers c ON 1=1 WHERE x IN (SELECT y FROM t)") == [
        "orders",
        "customers",
        "t",
    ]
    assert tables_in("INSERT INTO public.audit (a) VALUES (1)") == ["public.audit"]
    assert tables_in("not sql from anywhere") == []
    assert created_tables("CREATE TABLE a (x int);\nCREATE TABLE IF NOT EXISTS b (y int);") == [("a", 1), ("b", 2)]


def test_java_concatenated_urls_and_slashless_mappings():
    src = b"""
@RestController class VisitResource {
  @GetMapping("pets/visits") List<Visit> read(){ return null; }
}
class Client {
  Mono<X> a(){ return webClient.get().uri(hostname + "pets/visits?petId={petId}", ids).retrieve(); }
  Mono<X> b(){ return webClient.post().uri(base() + "/owners/" + ownerId + "/pets").retrieve(); }
  X c(){ return restTemplate.getForObject("http://vets-service/vets", X.class); }
}
"""
    f = facts_for("A.java", "java", src)
    assert routes(f) == {("GET", "/pets/visits")}
    assert {(c.target, c.method) for c in f.clients} == {
        ("/pets/visits", "GET"),
        ("/owners/{param}/pets", "POST"),
        ("http://vets-service/vets", "GET"),
    }
