"""Monorepos: modules and frontends in one repo, batches within it, libraries, and where frontend
calls really go."""

from __future__ import annotations

import pytest

from valxel_estate_mapper import catalog, queries
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import Evidence, RepoScope, Rewrite
from valxel_estate_mapper.readiness import readiness
from valxel_estate_mapper.store import InMemoryStore
from valxel_estate_mapper.workspace import owners_for

from .conftest import make_repo, write

SHOP = {
    "CODEOWNERS": """*                  @acme/platform
/services/orders/  @acme/orders-team
/services/billing/ @acme/billing
/web/              @acme/web
""",
    "settings.gradle": "rootProject.name = 'shop'\ninclude 'services:orders', 'services:billing', 'gateway', 'libs:common'\n",
    "services/orders/build.gradle": "plugins { id 'org.springframework.boot' version '3.3.0' }\n"
    "dependencies { implementation project(':libs:common') }\n",
    "services/orders/src/main/java/com/acme/orders/OrderController.java": """package com.acme.orders;
@RestController
@RequestMapping("/orders")
public class OrderController {
    @GetMapping("/{id}") public Order get(@PathVariable String id) { return null; }
    @PostMapping public Order create(@RequestBody Order o) { return null; }
}
""",
    "services/orders/src/main/resources/application.yml": """server:
  port: 8080
  servlet:
    context-path: /api
spring:
  datasource:
    url: jdbc:postgresql://orders-db.corp.example.com:5432/orders
""",
    "services/billing/build.gradle": "plugins { id 'org.springframework.boot' }\n"
    "dependencies { implementation project(':libs:common') }\n",
    "services/billing/src/main/java/com/acme/billing/BillingController.java": """package com.acme.billing;
@RestController
public class BillingController {
    @GetMapping("/invoices") public List<Invoice> all() {
        Order o = restTemplate.getForObject("http://orders/api/orders/" + id, Order.class);
        return null;
    }
}
""",
    "gateway/build.gradle": "plugins { id 'org.springframework.boot' }\n",
    "gateway/src/main/java/com/acme/gateway/GatewayApp.java": "package com.acme.gateway;\n@SpringBootApplication public class GatewayApp {}\n",
    "gateway/src/main/resources/application.yml": """spring:
  cloud:
    gateway:
      routes:
        - id: billing
          uri: lb://billing
          predicates:
            - Path=/billing/**
          filters:
            - StripPrefix=1
""",
    "libs/common/build.gradle": "plugins { id 'java-library' }\n",
    "libs/common/src/main/java/com/acme/common/Money.java": "package com.acme.common;\npublic record Money(long cents) {}\n",
    "web/package.json": """{"name": "@acme/web", "private": true,
 "scripts": {"dev": "vite", "build": "vite build"},
 "dependencies": {"react": "18.3.0", "react-dom": "18.3.0", "@acme/ui": "workspace:*"}}
""",
    "web/Dockerfile": "FROM nginx:1.27\nCOPY nginx.conf /etc/nginx/conf.d/default.conf\n",
    "web/nginx.conf": """server {
  listen 80;
  location /api/ { proxy_pass http://orders:8080; }
  location /billing/ { proxy_pass http://gateway:8080; }
}
""",
    "web/.env.production": "VITE_API_URL=/api\nDB_PASSWORD=never-read\n",
    "web/vite.config.ts": "export default defineConfig({ server: { proxy: { '/api': { target: 'http://localhost:8080' } } } })\n",
    "web/src/api.ts": """export const getOrder = (id: string) => fetch(`${import.meta.env.VITE_API_URL}/orders/${id}`);
export const invoices = () => axios.get('/billing/invoices');
""",
    "packages/ui/package.json": '{"name": "@acme/ui", "version": "1.0.0", "main": "dist/index.js", "dependencies": {"react": "18.3.0"}}\n',
    "packages/ui/src/Button.tsx": "export const Button = () => null;\n",
    "admin/package.json": '{"name": "admin", "private": true, "scripts": {"dev": "vite"}, "dependencies": {"react": "18.3.0"}}\n',
    "admin/vite.config.ts": "export default { server: { proxy: { '/api': 'http://localhost:8080' } } }\n",
    "admin/src/admin.ts": """export const order = () => fetch('/api/orders/1');
export const bills = () => fetch('/billing/invoices');
""",
}


@pytest.fixture
def shop(tmp_path):
    return make_repo(tmp_path, "shop", SHOP)


def run(store, repo, paths=()):
    job = Runner(store, StubClient()).run(new_job([RepoScope(repo=str(repo), paths=list(paths))]))
    assert job.error is None, job.error
    return job


def edges(store, kind=None):
    return {
        (e.source.split("/", 1)[1], e.target.split("/", 1)[1] if "/" in e.target else e.target, e.kind.value)
        for e in store.get_estate().edges
        if kind is None or e.kind.value == kind
    }


def test_modules_roles_and_owners(shop):
    store = InMemoryStore()
    run(store, shop)
    comps = {c.component: c for c in store.get_estate().components}
    assert {n: c.role for n, c in comps.items()} == {
        "admin": "frontend",
        "billing": "service",
        "common": "library",
        "gateway": "service",
        "orders": "service",
        "ui": "library",
        "web": "frontend",
    }
    assert comps["orders"].owners == ["@acme/orders-team"]
    assert comps["web"].owners == ["@acme/web"] and comps["common"].owners == ["@acme/platform"]
    assert comps["orders"].context_path() == "/api"


def test_library_dependencies_are_edges(shop):
    store = InMemoryStore()
    run(store, shop)
    assert edges(store, "module") == {
        ("orders", "common", "module"),
        ("billing", "common", "module"),
        ("web", "ui", "module"),
    }
    impact = queries.impact_of_change(store, "shop/common")
    assert sorted(impact["affected_by_level"][0]) == ["shop/billing", "shop/orders"]


def test_frontend_calls_land_on_the_right_backend(shop):
    store = InMemoryStore()
    run(store, shop)
    http = edges(store, "http")
    # web: ${VITE_API_URL}/orders/1 -> /api/orders/1 -> nginx /api/ -> orders
    assert ("web", "orders", "http") in http
    # web: /billing/invoices -> nginx /billing/ -> gateway
    assert ("web", "gateway", "http") in http
    # the gateway forwards /billing/** to billing
    assert ("gateway", "billing", "http") in http
    # admin has only a dev proxy to localhost: /api/orders/1 matches orders' routes under its context path
    assert ("admin", "orders", "http") in http
    # admin: /billing/invoices has no route of its own; the gateway's prefix covers it
    assert ("admin", "gateway", "http") in http
    assert ("billing", "orders", "http") in http
    assert "never-read" not in store.get_estate().model_dump_json()


def test_batches_within_a_repo_add_up(shop):
    store = InMemoryStore()
    first = run(store, shop, ["services/orders"])
    snap = store.get_snapshot("shop")
    assert [s.component for s in snap.summaries] == ["orders"]
    assert len(snap.components_discovered) == 7
    cov = queries.coverage(store)["repos"][0]
    assert cov["not_mapped_yet"] == ["admin", "billing", "common", "gateway", "ui", "web"]

    second = run(store, shop, ["web/**", "services/billing", "gateway", "libs/*", "packages/ui", "admin"])
    snap = store.get_snapshot("shop")
    assert len(snap.summaries) == 7
    assert snap.component_commits["orders"] == snap.component_commits["web"]  # same commit both runs
    assert second.counts.units < first.counts.units + second.counts.units  # orders wasn't mapped again
    assert ("web", "orders", "http") in edges(store)  # joined across the two batches

    with pytest.raises(ValueError, match="no component under nowhere"):
        from valxel_estate_mapper.jobs import _scoped

        _scoped([], ["nowhere"])


def test_freshness_is_per_component(shop):
    store = InMemoryStore()
    run(store, shop)
    head = write(
        shop,
        {"services/billing/src/main/java/com/acme/billing/Late.java": "package com.acme.billing;\nclass Late {}\n"},
    )
    fresh = readiness(store, "shop", components=["orders"], head=head)["checks"][0]
    assert fresh["status"] == "pass" and "nothing under the touched components changed" in fresh["detail"]
    stale = readiness(store, "shop", components=["billing"], head=head)["checks"][0]
    assert stale["status"] == "fail" and "services/billing" in stale["fix"]

    run(store, shop, ["services/billing"])  # re-map only what changed
    assert readiness(store, "shop", components=["billing"], head=head)["checks"][0]["status"] == "pass"


def test_module_edges_are_not_runtime_failures(shop):
    store = InMemoryStore()
    run(store, shop)
    check = next(
        c for c in readiness(store, "shop", components=["common"])["checks"] if c["check"] == "edges_seen_at_runtime"
    )
    assert check["status"] == "pass"  # a library's dependents are build-time edges, not traffic


def test_domains_by_path_and_by_owner(shop):
    store = InMemoryStore()
    run(store, shop)
    by_owner = catalog.draft(store, owners_as_domains=True)
    assert set(by_owner["catalogs"]) == {"orders", "billing", "web", "platform"}
    by_path = catalog.draft(
        store, overrides={"shop/services/**": "commerce", "shop/web": "experience", "shop": "platform"}
    )
    placed = {e["id"]: d for d, cat in by_path["catalogs"].items() for e in cat["components"]}
    assert placed["shop/orders"] == placed["shop/billing"] == "commerce"
    assert placed["shop/web"] == "experience" and placed["shop/common"] == "platform"
    orders = next(e for e in by_owner["catalogs"]["orders"]["components"])
    assert orders["owners"] == ["@acme/orders-team"] and orders["role"] == "service"
    assert by_owner["domains"]["orders"]["depends_on"] == {"platform": 1}  # the shared library


def test_other_build_systems(tmp_path):
    repo = make_repo(
        tmp_path,
        "poly",
        {
            "go/svc/go.mod": "module github.com/acme/svc\n\nrequire github.com/acme/lib v1.2.0\n",
            "go/svc/main.go": "package main\nfunc main() {}\n",
            "go/lib/go.mod": "module github.com/acme/lib\n",
            "go/lib/lib.go": "package lib\n",
            "py/api/pyproject.toml": '[project]\nname = "acme-api"\ndependencies = ["fastapi>=0.110", "acme_core"]\n',
            "py/api/app.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            "py/core/pyproject.toml": '[project]\nname = "acme_core"\n',
            "py/core/core.py": "X = 1\n",
            "bazel/svc/BUILD": 'java_binary(name = "svc", deps = ["//bazel/lib:core"])\n',
            "bazel/svc/Main.java": "class Main {}\n",
            "bazel/lib/BUILD": 'java_library(name = "core")\n',
            "bazel/lib/Core.java": "class Core {}\n",
            "bazel/unused/BUILD": 'java_library(name = "unused")\n',
            "nx/apps/shop/project.json": '{"name": "shop", "projectType": "application"}\n',
            "nx/apps/shop/main.ts": "export {}\n",
            "nx/libs/auth/project.json": '{"name": "auth", "projectType": "library"}\n',
            "nx/libs/auth/index.ts": "export {}\n",
        },
    )
    store = InMemoryStore()
    run(store, repo)
    roles = {c.component: c.role for c in store.get_estate().components}
    # Two modules called svc and two called lib: their parent directory tells them apart.
    assert roles["go-svc"] == roles["bazel-svc"] == "service"
    assert roles["go-lib"] == roles["bazel-lib"] == "library"
    assert roles["api"] == "service" and roles["core"] == "library"
    assert roles["shop"] == "service" and roles["auth"] == "library"
    assert "unused" not in roles  # Bazel packages nothing deploys stay code, not components
    mods = edges(store, "module")
    assert ("go-svc", "go-lib", "module") in mods  # go.mod require
    assert ("bazel-svc", "bazel-lib", "module") in mods  # Bazel //bazel/lib:core
    assert ("api", "core", "module") in mods


def test_maven_libraries_across_repos(tmp_path):
    lib = make_repo(
        tmp_path,
        "common",
        {
            "pom.xml": "<project><groupId>com.acme</groupId><artifactId>common</artifactId></project>\n",
            "src/main/java/com/acme/Money.java": "package com.acme;\nclass Money {}\n",
        },
    )
    app = make_repo(
        tmp_path,
        "claims",
        {
            "pom.xml": """<project><groupId>com.acme</groupId><artifactId>claims</artifactId><packaging>war</packaging>
  <dependencyManagement><dependencies><dependency><groupId>com.acme</groupId><artifactId>other</artifactId></dependency></dependencies></dependencyManagement>
  <dependencies>
    <dependency><groupId>com.acme</groupId><artifactId>common</artifactId><version>1.0</version></dependency>
    <dependency><groupId>org.springframework</groupId><artifactId>spring-web</artifactId></dependency>
  </dependencies></project>
""",
            "src/main/java/com/acme/Claims.java": "package com.acme;\nclass Claims {}\n",
        },
    )
    store = InMemoryStore()
    Runner(store, StubClient()).run(new_job([RepoScope(repo=str(lib)), RepoScope(repo=str(app))]))
    module_edges = [(e.source, e.target, e.detail) for e in store.get_estate().edges if e.kind.value == "module"]
    assert module_edges == [("claims/claims", "common/common", "com.acme:common")]
    roles = {c.component: c.role for c in store.get_estate().components}
    assert roles == {"claims": "service", "common": "library"}


def test_codeowners_rules():
    rules = [
        ("*", ["@acme/all"]),
        ("docs/", ["@acme/docs"]),
        ("/services/orders/", ["@acme/orders"]),
        ("apps/*/web", ["@acme/web"]),
    ]
    assert owners_for("services/orders", rules) == ["@acme/orders"]
    assert owners_for("services/orders/api", rules) == ["@acme/orders"]
    assert owners_for("services/billing", rules) == ["@acme/all"]
    assert owners_for("tools/docs", rules) == ["@acme/docs"]  # unanchored: at any depth
    assert owners_for("apps/shop/web", rules) == ["@acme/web"]


def test_rewrites():
    ev = Evidence(path="x", line=1)
    assert Rewrite(prefix="/api/", replacement="/", evidence=ev).apply("/api/orders/1") == "/orders/1"
    assert Rewrite(prefix="/api", evidence=ev).apply("/api/orders") == "/api/orders"
    assert Rewrite(prefix="/billing/**", strip=1, evidence=ev).apply("/billing/invoices") == "/invoices"
    assert Rewrite(prefix="/v1/", replacement="/internal/v1", evidence=ev).apply("/v1/x") == "/internal/v1/x"
    assert Rewrite(prefix="/api", evidence=ev).apply("/apis") is None


def rewrites_of(path, text):
    from valxel_estate_mapper.parsers import config_facts, is_config_file

    assert is_config_file(path), path
    return [
        r.model_dump(exclude={"evidence"}, exclude_defaults=True) for r in config_facts(path, text.encode()).rewrites
    ]


def test_proxy_and_gateway_formats():
    assert rewrites_of(
        "web/proxy.conf.json", '{"/api": {"target": "http://orders:8080", "pathRewrite": {"^/api": ""}}}'
    ) == [{"prefix": "/api", "host": "orders", "replacement": ""}]
    assert rewrites_of(
        "web/src/setupProxy.js",
        """module.exports = app => {
  app.use(createProxyMiddleware('/api', { target: 'http://backend:8080', pathRewrite: { '^/api': '/v1' } }));
  app.use(createProxyMiddleware({ pathFilter: '/files', target: 'https://cdn.example.com' }));
};""",
    ) == [
        {"prefix": "/api", "host": "backend", "replacement": "/v1"},
        {"prefix": "/files", "host": "cdn.example.com"},
    ]
    assert rewrites_of(
        "web/vite.config.ts",
        """export default defineConfig({ server: { proxy: {
  '/api': { target: 'http://localhost:3000', changeOrigin: true, rewrite: (path) => path.replace(/^\\/api/, '') },
} } })""",
    ) == [{"prefix": "/api", "replacement": ""}]
    assert rewrites_of(
        "deploy/nginx/default.conf",
        """upstream backend { server orders-svc:8080; }
server {
  location /api/ { proxy_pass http://backend/; }
  location ~ ^/legacy/(.*)$ { rewrite ^/legacy/(.*)$ /$1 break; proxy_pass http://legacy:9000; }
  location / { root /usr/share/nginx/html; }
}""",
    ) == [
        {"prefix": "/api/", "host": "orders-svc", "replacement": "/"},
        {"prefix": "/legacy/", "host": "legacy", "replacement": "/"},
    ]
    assert rewrites_of(
        "gateway/src/main/resources/application.properties",
        """zuul.routes.orders.path=/orders/**
zuul.routes.orders.serviceId=orders-service
zuul.routes.legacy.path=/old/**
zuul.routes.legacy.url=https://legacy.corp.example.com
zuul.routes.legacy.strip-prefix=false
spring.cloud.gateway.routes[0].uri=lb://billing
spring.cloud.gateway.routes[0].predicates[0]=Path=/bills/**,/invoices/**
spring.cloud.gateway.routes[0].filters[0]=RewritePath=/bills/(?<rest>.*), /v2/${rest}
""",
    ) == [
        {"prefix": "/bills/**", "host": "billing", "replacement": "/v2/"},
        {"prefix": "/invoices/**", "host": "billing", "replacement": "/v2/"},
        {"prefix": "/orders/**", "host": "orders-service", "replacement": "/"},
        {"prefix": "/old/**", "host": "legacy.corp.example.com"},
    ]


def test_frontend_config_values():
    from valxel_estate_mapper.parsers import config_facts

    env = config_facts(
        "web/src/environments/environment.prod.ts",
        b"""export const environment = {
  production: true,
  apiUrl: 'https://api.shop.example.com/v1',
  authBase: '/auth',
};""",
    )
    assert [(e.key, e.host, e.path) for e in env.config_endpoints] == [
        ("environment.apiUrl", "api.shop.example.com", "/v1")
    ]
    assert [(v.key, v.value) for v in env.config_values] == [("environment.authBase", "/auth")]
    dev = "web/src/environments/environment.development.ts"
    from valxel_estate_mapper.parsers import is_config_file

    assert not is_config_file(dev) and not is_config_file("web/.env.local")
    props = config_facts(
        "svc/src/main/resources/application.properties", b"server.servlet.context-path=/claims\nserver.port=8080\n"
    )
    assert [(v.key, v.value) for v in props.config_values] == [("context-path", "/claims")]


class _Together:
    """A client whose first call in each job waits until both jobs have started mapping: by then
    each has read the repo's snapshot, and neither has written one."""

    model = "fake"

    def __init__(self):
        import threading

        self.stub = StubClient()
        self.barrier = threading.Barrier(2, timeout=10)
        self.waited: set[str] = set()
        self.lock = threading.Lock()

    def extract(self, req):
        if req.unit.unit_id.split("#", 1)[0].startswith(("services/orders", "services/billing")):
            key = req.unit.unit_id.split("/", 2)[1]
            with self.lock:
                first = key not in self.waited
                self.waited.add(key)
            if first:
                self.barrier.wait()
        return self.stub.extract(req)


def test_scoped_runs_of_one_repo_at_once_keep_each_others_work(shop):
    import threading

    store = InMemoryStore()
    client = _Together()
    runner = Runner(store, client)
    jobs = [new_job([RepoScope(repo=str(shop), paths=[p])]) for p in ("services/orders", "services/billing")]
    threads = [threading.Thread(target=runner.run, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(j.error is None for j in jobs), [j.error for j in jobs]
    snap = store.get_snapshot("shop")
    assert sorted(s.component for s in snap.summaries) == ["billing", "orders"]
    assert set(snap.component_trees) == {"billing", "orders"}
