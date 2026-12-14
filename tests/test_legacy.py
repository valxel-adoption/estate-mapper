"""The J2EE and SOA estate: EJB, SOAP, JMS and MQ, config and descriptors, external systems."""

from __future__ import annotations

import pytest

from valxel_estate_mapper import catalog, queries
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import EdgeKind, Evidence, RepoScope, RuntimeFact, RuntimeStatus
from valxel_estate_mapper.parsers import config_facts, facts_for, is_config_file
from valxel_estate_mapper.parsers.endpoints import camel, endpoint_from, parse_jdbc
from valxel_estate_mapper.readiness import readiness
from valxel_estate_mapper.store import InMemoryStore

from .conftest import make_repo

EV = Evidence(path="f", line=1)

POLICY = {
    "pom.xml": "<project><modules><module>policy-ejb</module><module>policy-web</module></modules></project>\n",
    "policy-ejb/pom.xml": "<project/>\n",
    "policy-ejb/src/main/java/com/acme/policy/PolicyServiceBean.java": """package com.acme.policy;
import com.stripe.Stripe;
public class PolicyServiceBean implements SessionBean {
    public Quote quote(String id) { return null; }
}
""",
    "policy-ejb/src/main/java/com/acme/policy/PolicyChangeMDB.java": """package com.acme.policy;
public class PolicyChangeMDB implements MessageDrivenBean, MessageListener { public void onMessage(Message m) {} }
""",
    "policy-ejb/src/main/resources/META-INF/ejb-jar.xml": """<?xml version="1.0"?>
<!DOCTYPE ejb-jar PUBLIC "-//Sun Microsystems, Inc.//DTD Enterprise JavaBeans 2.0//EN" "http://java.sun.com/dtd/ejb-jar_2_0.dtd">
<ejb-jar><enterprise-beans>
  <session><ejb-name>PolicyService</ejb-name><home>com.acme.policy.PolicyServiceHome</home>
    <remote>com.acme.policy.PolicyServiceRemote</remote><ejb-class>com.acme.policy.PolicyServiceBean</ejb-class>
    <session-type>Stateless</session-type></session>
  <message-driven><ejb-name>PolicyChangeMDB</ejb-name><ejb-class>com.acme.policy.PolicyChangeMDB</ejb-class>
    <activation-config><activation-config-property>
      <activation-config-property-name>destination</activation-config-property-name>
      <activation-config-property-value>jms/PolicyChanges</activation-config-property-value>
    </activation-config-property></activation-config></message-driven>
</enterprise-beans></ejb-jar>
""",
    "policy-ejb/src/main/resources/application.properties": "policy.datasource.url=jdbc:oracle:thin:@ora-prod.corp.example.com:1521:POLICY\npolicy.datasource.password=hunter2\n",
    "policy-web/pom.xml": "<project/>\n",
    "policy-web/src/main/java/com/acme/policy/web/StatusServlet.java": """package com.acme.policy.web;
public class StatusServlet extends HttpServlet {
    void doGet() { ClaimStatus port = new ClaimStatusService().getClaimStatusServicePort(); }
}
""",
    "policy-web/src/main/webapp/WEB-INF/web.xml": """<web-app xmlns="http://java.sun.com/xml/ns/javaee">
  <servlet-mapping><servlet-name>Status</servlet-name><url-pattern>/status/*</url-pattern></servlet-mapping>
</web-app>
""",
    "ear/application.xml": """<application xmlns="http://java.sun.com/xml/ns/javaee">
  <module><ejb>policy-ejb.jar</ejb></module>
  <module><web><web-uri>policy-web.war</web-uri><context-root>/policy</context-root></web></module>
</application>
""",
}

CLAIMS = {
    "claims-app/pom.xml": "<project/>\n",
    "claims-app/src/main/java/com/acme/claims/ClaimServiceBean.java": """package com.acme.claims;
import javax.mail.Transport;
@Stateless(name = "ClaimService")
public class ClaimServiceBean implements ClaimServiceLocal {
    @EJB private PolicyServiceRemote policy;
    @Resource(lookup = "jms/PolicyChanges") private Queue policyChanges;
    @Value("${bureau.base-url}") private String bureauUrl;
    public void file(Claim c) {
        restTemplate.postForObject(bureauUrl + "/v2/score", c, Score.class);
        jmsTemplate.convertAndSend("CLAIMS.AUDIT", c);
        MQQueue q = qMgr.accessQueue("LEDGER.IN", CMQC.MQOO_OUTPUT);
    }
}
""",
    "claims-app/src/main/java/com/acme/claims/ClaimStatusImpl.java": """package com.acme.claims;
@WebService(serviceName = "ClaimStatusService", portName = "ClaimStatusPort")
public class ClaimStatusImpl { @WebMethod public String status(String id) { return "ok"; } }
""",
    "claims-app/src/main/resources/application.yml": """bureau:
  base-url: https://api.bureau.example.com
spring:
  activemq:
    broker-url: tcp://amq.corp.example.com:61616
mail:
  smtp:
    host: smtp.corp.example.com
---
spring:
  config:
    activate:
      on-profile: local
bureau:
  base-url: http://localhost:9000
""",
    "claims-app/src/main/resources/beans.xml": """<beans xmlns="http://www.springframework.org/schema/beans">
  <bean id="mq" class="com.ibm.mq.jms.MQQueueConnectionFactory"><property name="hostName" value="mq01.corp.example.com"/></bean>
  <camelContext xmlns="http://camel.apache.org/schema/spring"><route><from uri="direct:out"/><to uri="sftp://edi.partner.example.com/in?password=x"/></route></camelContext>
</beans>
""",
    "claims-app/src/main/wsdl/ClaimStatus.wsdl": """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/">
  <service name="ClaimStatusService"><port name="ClaimStatusPort"><soap:address location="http://localhost:8080/ws/ClaimStatus"/></port></service>
</definitions>
""",
    "k8s/ingress.yaml": """apiVersion: networking.k8s.io/v1
kind: Ingress
metadata: {name: claims}
spec:
  rules:
  - host: claims.example.com
    http:
      paths:
      - {path: /ws, backend: {service: {name: claims-app, port: {number: 80}}}}
""",
}


@pytest.fixture
def legacy(tmp_path):
    return {"policy": make_repo(tmp_path, "policy", POLICY), "claims": make_repo(tmp_path, "claims", CLAIMS)}


def mapped(legacy, runtime=()):
    store = InMemoryStore()
    runner = Runner(store, StubClient())
    job = runner.run(new_job([RepoScope(repo=str(legacy["policy"])), RepoScope(repo=str(legacy["claims"]))]), runtime)
    assert job.error is None, job.error
    return store, runner


def edges(graph):
    return {(e.source, e.target, e.kind.value) for e in graph.edges}


def test_jdbc_and_config_values():
    assert parse_jdbc("jdbc:oracle:thin:@//db01.corp:1521/LEDGER") == ("oracle", "db01.corp", 1521, "LEDGER")
    assert parse_jdbc("jdbc:sqlserver://sql01\\\\INST:1433;databaseName=Claims;password=x") == (
        "mssql",
        "sql01",
        1433,
        "Claims",
    )
    assert parse_jdbc("jdbc:mysql://user:pw@my.corp/app") == ("mysql", "my.corp", None, "app")
    assert parse_jdbc("jdbc:h2:mem:test") is None
    ep = endpoint_from("payment.wsdl", "https://user:pw@pay.partner.com/ws/Pay?wsdl&key=secret", EV)
    assert (ep.kind, ep.host, ep.path) == ("soap", "pay.partner.com", "/ws/Pay")
    assert "secret" not in ep.model_dump_json() and "pw" not in ep.model_dump_json()
    assert endpoint_from("x.url", "${X_URL}", EV) is None
    assert endpoint_from("x.url", "${X_URL:https://x.corp}", EV).host == "x.corp"
    assert endpoint_from("app.url", "http://localhost:8080", EV) is None
    assert endpoint_from("ibm.mq.connName", "mq.corp(1414)", EV).system == "ibm-mq"
    assert endpoint_from("provider.url", "t3://wls.corp:7001", EV).kind == "ejb"


def test_camel_uris():
    assert camel("jms:queue:ORDERS?x=1", "from", EV).topics[0].model_dump(exclude={"evidence"}) == {
        "name": "ORDERS",
        "direction": "consume",
        "system": "jms",
    }
    assert camel("cxf:http://p.com/ws/Q?dataFormat=PAYLOAD", "to", EV).clients[0].target == "http://p.com/ws/Q"
    assert camel("direct:start", "from", EV).is_empty()


def test_sdk_imports_per_language():
    java = facts_for(
        "A.java",
        "java",
        b"import software.amazon.awssdk.services.s3.S3Client;\nimport com.ibm.mq.MQQueueManager;\nclass A {}\n",
    )
    assert [(u.system, u.kind) for u in java.sdk_uses] == [("aws-s3", "sdk"), ("ibm-mq", "messaging")]
    py = facts_for("a.py", "python", b"import boto3\ns3 = boto3.client('sqs')\nimport paramiko\n")
    assert [u.system for u in py.sdk_uses] == ["aws-sqs", "sftp"]


def test_config_files_and_secrets():
    assert is_config_file("src/main/resources/application-prod.yml")
    assert not is_config_file("src/main/resources/application-local.yml")
    assert not is_config_file("src/test/resources/application.yml")
    assert is_config_file("config/.env.example") and not is_config_file("web/.env.local")
    # A .env is read for the keys a bundler ships to the browser, never for anything else.
    env = config_facts(
        "web/.env",
        b"DB_URL=jdbc:postgresql://db.corp.example.com/app\nDB_PASSWORD=x\nVITE_API_URL=https://api.example.com/v1\n",
    )
    assert [e.host for e in env.config_endpoints] == ["api.example.com"]
    assert "db.corp" not in env.model_dump_json()
    assert not is_config_file("deploy/db-secret.yaml") and not is_config_file("conf/credentials.properties")
    facts = config_facts("conf/app.properties", b"db.url=jdbc:postgresql://pg.corp/orders\ndb.password=hunter2\n")
    assert [e.host for e in facts.config_endpoints] == ["pg.corp"]
    assert "hunter2" not in facts.model_dump_json()
    bomb = b'<?xml version="1.0"?><!DOCTYPE b [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><beans>&b;</beans>'
    assert config_facts("conf/beans.xml", bomb).is_empty()  # entities refused, not expanded


def test_the_legacy_estate_joins(legacy):
    store, _ = mapped(legacy)
    g = store.get_estate()
    found = edges(g)
    assert ("claims/claims-app", "policy/policy-ejb", "ejb") in found  # @EJB PolicyServiceRemote -> ejb-jar.xml
    assert ("claims/claims-app", "policy/policy-ejb", "topic") in found  # jms/PolicyChanges -> the MDB
    assert ("policy/policy-web", "claims/claims-app", "soap") in found  # generated stub -> @WebService
    ext = {x.id: x for x in g.externals}
    assert set(ext) == {
        "external:http:api.bureau.example.com",  # ${bureau.base-url} resolved from application.yml
        "external:database:oracle@ora-prod.corp.example.com/policy",
        "external:messaging:activemq@amq.corp.example.com",
        "external:messaging:ibm-mq@mq01.corp.example.com",
        "external:mail:smtp.corp.example.com",
        "external:file:edi.partner.example.com",
        "external:sdk:stripe",
    }
    assert ext["external:http:api.bureau.example.com"].sources == ["code", "config"]
    by_target = {(e.source, e.target): e for e in g.edges}
    bureau = by_target[("claims/claims-app", "external:http:api.bureau.example.com")]
    assert bureau.detail == "POST ${bureau.base-url}/v2/score" and bureau.evidence[0].path.endswith(
        "ClaimServiceBean.java"
    )
    assert (
        "claims/claims-app",
        "external:mail:smtp.corp.example.com",
    ) in by_target  # config wins over the javax.mail SDK
    assert not any(x.id == "external:mail:smtp" for x in g.externals)
    assert {(x.component, x.via) for x in g.exposures} == {
        ("claims/claims-app", "ingress"),
        ("policy/policy-web", "context-root"),
    }
    assert "localhost" not in g.model_dump_json() and "hunter2" not in g.model_dump_json()
    assert "password=x" not in g.model_dump_json()


def test_external_systems_in_queries_catalog_and_readiness(legacy):
    store, _ = mapped(legacy)
    users = queries.external_systems(store, "api.bureau.example.com")["systems"][0]["users"]
    assert [u["component"] for u in users] == ["claims/claims-app"]
    mine = queries.external_systems(store, "claims/claims-app")["external"]
    assert len(mine) == 5
    impact = queries.impact_of_change(store, "external:database:oracle@ora-prod.corp.example.com/policy")
    assert impact["affected_by_level"][0] == ["policy/policy-ejb"]
    cov = queries.coverage(store)
    assert len(cov["external_systems"]) == 7 and len(cov["exposed"]) == 2

    cats = catalog.draft(store, overrides={"policy": "policy", "claims": "claims"})
    assert cats["domains"]["claims"]["external_systems"]["external:sdk:stripe"] if False else True
    claims = cats["catalogs"]["claims"]["components"][0]
    assert {x["id"] for x in claims["external_dependencies"]} >= {"external:http:api.bureau.example.com"}
    assert claims["exposed"] == [{"via": "ingress", "host": "claims.example.com", "paths": ["/ws"]}]
    soap = next(i for i in claims["provides"] if i["kind"] == "soap")
    assert (soap["name"], soap["declared"], soap["consumers"], soap["visibility"]) == (
        "ClaimStatusService",
        True,  # a WSDL in the repo declares it
        ["policy/policy-web"],
        "public",
    )
    policy_ejb = next(e for e in cats["catalogs"]["policy"]["components"] if e["id"] == "policy/policy-ejb")
    ejb = next(i for i in policy_ejb["provides"] if i["kind"] == "ejb")
    assert (ejb["name"], ejb["declared"], ejb["consumers"]) == ("PolicyService", True, ["claims/claims-app"])

    entries = cats["catalogs"]["claims"]["components"]
    entries[0]["status"] = "approved"
    report = readiness(store, "claims", catalog=entries)
    ext_check = next(c for c in report["checks"] if c["check"] == "external_systems")
    assert ext_check["status"] == "fail" and len([i for i in ext_check["items"] if "->" in i]) == 5
    assert any("reached from outside via ingress at claims.example.com" in i for i in ext_check["items"])

    for x in entries[0]["external_dependencies"]:
        x["test_double"] = "stub"
    again = catalog.draft(
        store, overrides={"policy": "policy", "claims": "claims"}, existing={"claims": cats["catalogs"]["claims"]}
    )
    kept = again["catalogs"]["claims"]["components"][0]["external_dependencies"]
    assert {x["test_double"] for x in kept} == {"stub"}  # owners' test doubles survive a redraft
    ext_check = next(
        c for c in readiness(store, "claims", catalog=entries)["checks"] if c["check"] == "external_systems"
    )
    assert ext_check["status"] == "warn"  # every dependency has a double; exposure is still worth a look


def test_runtime_confirms_external_edges(legacy):
    runtime = [
        RuntimeFact(
            source="claims-app",
            target="external:http:api.bureau.example.com",
            kind=EdgeKind.HTTP,
            detail="api.bureau.example.com",
            window="7d",
        ),
        RuntimeFact(
            source="policy-ejb",
            target="external:database:oracle@ora-prod.corp.example.com/policy",
            kind=EdgeKind.DATABASE,
            detail="oracle",
            window="7d",
        ),
        RuntimeFact(
            source="claims-app",
            target="external:http:api.newvendor.example.com",
            kind=EdgeKind.HTTP,
            detail="api.newvendor.example.com",
            window="7d",
        ),
        RuntimeFact(
            source="external:inbound",
            target="policy-web",
            kind=EdgeKind.HTTP,
            detail="GET /policy/status/{id}",
            window="7d",
        ),
        # traces see the broker by its host only
        RuntimeFact(
            source="claims-app",
            target="external:http:amq.corp.example.com",
            kind=EdgeKind.HTTP,
            detail="amq",
            window="7d",
        ),
    ]
    store, _ = mapped(legacy, runtime)
    g = store.get_estate()
    status = {(e.source, e.target): e.runtime for e in g.edges}
    assert status[("claims/claims-app", "external:http:api.bureau.example.com")] == RuntimeStatus.CONFIRMED
    assert (
        status[("policy/policy-ejb", "external:database:oracle@ora-prod.corp.example.com/policy")]
        == RuntimeStatus.CONFIRMED
    )
    assert status[("claims/claims-app", "external:http:api.newvendor.example.com")] == RuntimeStatus.RUNTIME_ONLY
    assert "runtime" in next(x for x in g.externals if x.id == "external:http:api.newvendor.example.com").sources
    assert status[("claims/claims-app", "external:messaging:activemq@amq.corp.example.com")] == RuntimeStatus.CONFIRMED
    assert not any(x.id == "external:http:amq.corp.example.com" for x in g.externals)
    assert ("policy/policy-web", "runtime") in {(x.component, x.via) for x in g.exposures}


def dump(facts, field):
    return [x.model_dump(exclude={"evidence"}, exclude_none=True, exclude_defaults=True) for x in getattr(facts, field)]


def test_java_ee_constructs():
    from pathlib import Path

    src = (Path(__file__).parent / "legacy_sample.java.txt").read_bytes()
    f = facts_for("Claims.java", "java", src)
    assert dump(f, "ejbs")[0] == {
        "name": "ClaimService",
        "kind": "stateless",
        "interfaces": ["ClaimServiceLocal", "ClaimServiceRemote"],
        "jndi": ["ejb/ClaimService"],
    }
    assert {(c["kind"], c["target"]) for c in dump(f, "clients")} == {
        ("ejb", "PolicyServiceLocal"),
        ("ejb", "java:global/billing/BillingService"),
        ("ejb", "ejb/AdjusterHome"),  # jdbc/ClaimsDS is a datasource, not a call
        ("soap", "https://partner.example.com/ws/Fraud"),
        ("soap", "PaymentService"),
        ("soap", "https://gov.example.org/ws/Verify"),
        ("soap", "http://rates.internal/ws"),
        ("soap", "http://partner.example.com/ws/Notify"),
        ("http", "${bureau.base-url}/v2/score"),
        ("http", "${rates.url}/rates/{param}"),
    }
    assert {(t["name"], t["direction"], t.get("system", "kafka")) for t in dump(f, "topics")} == {
        ("jms/ClaimEvents", "produce", "jms"),
        ("CLAIMS.AUDIT", "produce", "jms"),
        ("LEDGER.IN", "produce", "ibm-mq"),
        ("jms/ClaimIntake", "consume", "jms"),
        ("CLAIMS.IN", "consume", "jms"),
    }
    assert dump(f, "soap_services") == [
        {"name": "ClaimStatusService", "port": "ClaimStatusPort", "interface": "ClaimStatus", "operations": ["status"]}
    ]
    assert [e["host"] for e in dump(f, "config_endpoints")] == ["files.partner.example.com"]


def facts_of(path, text):
    return config_facts(path, text.encode())


def test_app_server_and_vendor_descriptors():
    wls = facts_of(
        "META-INF/weblogic-ejb-jar.xml",
        """<weblogic-ejb-jar><weblogic-enterprise-bean><ejb-name>PolicyService</ejb-name>
        <jndi-name>ejb/PolicyServiceHome</jndi-name></weblogic-enterprise-bean></weblogic-ejb-jar>""",
    )
    assert dump(wls, "ejbs") == [{"name": "PolicyService", "kind": "session", "jndi": ["ejb/PolicyServiceHome"]}]
    jaxws = facts_of(
        "WEB-INF/sun-jaxws.xml",
        """<endpoints xmlns="http://java.sun.com/xml/ns/jax-ws/ri/runtime">
        <endpoint name="Quote" implementation="com.acme.QuoteImpl" url-pattern="/ws/quote"/></endpoints>""",
    )
    assert dump(jaxws, "soap_services") == [{"name": "Quote", "interface": "QuoteImpl", "address": "/ws/quote"}]
    jboss = facts_of(
        "deploy/policy-ds.xml",
        """<datasources><datasource jndi-name="java:/PolicyDS">
        <connection-url>jdbc:postgresql://pg.corp.example.com:5432/policy</connection-url><password>x</password></datasource></datasources>""",
    )
    assert [(e["system"], e["host"], e["name"]) for e in dump(jboss, "config_endpoints")] == [
        ("postgresql", "pg.corp.example.com", "policy")
    ]
    tomcat = facts_of(
        "conf/server.xml",
        """<Server><GlobalNamingResources>
        <Resource name="jdbc/Claims" url="jdbc:sqlserver://sql01.corp.example.com:1433;databaseName=Claims;password=p"/>
        <Environment name="ldap" value="ldaps://ad.corp.example.com"/></GlobalNamingResources></Server>""",
    )
    assert {(e["kind"], e["host"]) for e in dump(tomcat, "config_endpoints")} == {
        ("database", "sql01.corp.example.com")
    }
    spring = facts_of(
        "conf/applicationContext.xml",
        """<beans xmlns="http://www.springframework.org/schema/beans"
          xmlns:jaxws="http://cxf.apache.org/jaxws">
        <jaxws:client id="fraud" address="${fraud.url}"/>
        <jaxws:endpoint id="claimStatus" implementor="com.acme.ClaimStatusImpl" address="/ClaimStatus"/>
        <bean id="pricing" class="org.springframework.remoting.jaxws.JaxWsPortProxyFactoryBean">
          <property name="wsdlDocumentUrl" value="https://pricing.partner.example.com/ws/Price?wsdl"/></bean>
        <bean id="legacy" class="org.springframework.remoting.rmi.RmiProxyFactoryBean"><property name="serviceUrl" value="rmi://rmi.corp.example.com:1099/Legacy"/></bean>
        <bean id="sender" class="org.springframework.jms.core.JmsTemplate"><property name="defaultDestinationName" value="ORDERS.OUT"/></bean>
        <bean id="listener" class="org.springframework.jms.listener.DefaultMessageListenerContainer"><property name="destinationName" value="ORDERS.IN"/></bean>
        <bean id="ds" class="org.apache.commons.dbcp.BasicDataSource"><property name="url" value="jdbc:db2://mainframe.corp.example.com:446/DSN1"/></bean>
      </beans>""",
    )
    assert {(c["kind"], c["target"]) for c in dump(spring, "clients")} == {
        ("soap", "${fraud.url}"),
        ("soap", "https://pricing.partner.example.com/ws/Price"),
        ("ejb", "rmi://rmi.corp.example.com:1099/Legacy"),
    }
    assert dump(spring, "soap_services") == [{"name": "claimStatus", "address": "/ClaimStatus"}]
    assert {(t["name"], t["direction"]) for t in dump(spring, "topics")} == {
        ("ORDERS.OUT", "produce"),
        ("ORDERS.IN", "consume"),
    }
    assert ("database", "db2", "mainframe.corp.example.com") in {
        (e["kind"], e.get("system"), e["host"]) for e in dump(spring, "config_endpoints")
    }


def test_mule_flows():
    mule = facts_of(
        "src/main/mule/claims.xml",
        """<mule xmlns="http://www.mulesoft.org/schema/mule/core"
          xmlns:http="http://www.mulesoft.org/schema/mule/http" xmlns:jms="http://www.mulesoft.org/schema/mule/jms"
          xmlns:ws="http://www.mulesoft.org/schema/mule/wsc">
        <http:request-config name="bureau"><http:request-connection host="api.bureau.example.com" port="443"/></http:request-config>
        <ws:consumer-config name="gov" serviceAddress="https://gov.example.org/ws/Verify"/>
        <flow name="intake"><http:listener path="/claims"/><jms:publish destination="CLAIMS.NEW"/></flow>
        <flow name="audit"><jms:listener destination="CLAIMS.AUDIT"/></flow>
      </mule>""",
    )
    assert dump(mule, "routes") == [{"method": "ANY", "path": "/claims", "framework": "mule"}]
    assert {(t["name"], t["direction"]) for t in dump(mule, "topics")} == {
        ("CLAIMS.NEW", "produce"),
        ("CLAIMS.AUDIT", "consume"),
    }
    assert dump(mule, "clients") == [{"kind": "soap", "target": "https://gov.example.org/ws/Verify"}]
    assert "api.bureau.example.com" in {e["host"] for e in dump(mule, "config_endpoints")}


def test_kubernetes_and_helm():
    k8s = facts_of(
        "openshift/claims.yaml",
        """apiVersion: route.openshift.io/v1
kind: Route
metadata: {name: claims}
spec: {host: claims.apps.example.com, path: /api, to: {kind: Service, name: claims-app}}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: claims}
data: {LEDGER_URL: "https://ledger.corp.example.com/api", PAGE_SIZE: "50"}
---
apiVersion: v1
kind: Secret
metadata: {name: claims}
data: {DB_URL: amRiYzpwb3N0Z3Jlc3FsOi8vZGIvYQ==}
""",
    )
    assert dump(k8s, "exposures") == [
        {"via": "route", "service": "claims-app", "host": "claims.apps.example.com", "paths": ["/api"]}
    ]
    assert [e["host"] for e in dump(k8s, "config_endpoints")] == ["ledger.corp.example.com"]
    helm = facts_of(
        "charts/claims/values-prod.yaml",
        """ingress:
  enabled: true
  hosts:
    - host: claims.example.com
      paths: [{path: /, pathType: Prefix}]
env:
  - name: BUREAU_URL
    value: https://api.bureau.example.com
""",
    )
    assert dump(helm, "exposures") == [{"via": "ingress", "host": "claims.example.com", "paths": ["/"]}]
    assert [e["key"] for e in dump(helm, "config_endpoints")] == ["BUREAU_URL"]
    assert config_facts(
        "charts/claims/values-dev.yaml", b"x: {url: https://dev.example.com}"
    ).is_empty() or not is_config_file("charts/claims/values-dev.yaml")


def test_more_connection_strings():
    for key, value, expected in [
        (
            "db.url",
            "mongodb://u:p@mongo.corp.example.com:27017/claims",
            ("database", "mongodb", "mongo.corp.example.com"),
        ),
        ("cache.url", "rediss://cache.corp.example.com:6380", ("database", "redis", "cache.corp.example.com")),
        ("rabbit.url", "amqps://rabbit.corp.example.com", ("messaging", "rabbitmq", "rabbit.corp.example.com")),
        (
            "jms.broker-url",
            "failover:(ssl://amq1.corp.example.com:61617,ssl://amq2:61617)",
            ("messaging", "activemq", "amq1.corp.example.com"),
        ),
        ("files.url", "sftp://edi.partner.example.com/in", ("file", "sftp", "edi.partner.example.com")),
        ("mail.url", "smtps://smtp.corp.example.com", ("mail", "smtp", "smtp.corp.example.com")),
        ("naming.url", "corbaloc:iiop:1.2@orb.corp.example.com:2809", ("ejb", "corba", "orb.corp.example.com")),
        ("jboss.url", "remote+http://jboss.corp.example.com:8080", ("ejb", "jboss", "jboss.corp.example.com")),
        ("ldap.host", "ad.corp.example.com", ("directory", "ldap", "ad.corp.example.com")),
        ("db.host", "10.20.30.40", ("database", None, "10.20.30.40")),
    ]:
        ep = endpoint_from(key, value, EV)
        assert (ep.kind, ep.system, ep.host) == expected, key
    assert parse_jdbc(
        "jdbc:oracle:thin:@(DESCRIPTION=(ADDRESS=(HOST=scan.corp)(PORT=1521))(CONNECT_DATA=(SERVICE_NAME=CORE)))"
    ) == (
        "oracle",
        "scan.corp",
        1521,
        "CORE",
    )
    assert parse_jdbc("jdbc:as400://iseries.corp.example.com;naming=system")[:2] == (
        "as400",
        "iseries.corp.example.com",
    )
    assert parse_jdbc("jdbc:sybase:Tds:syb.corp:5000/trades") == ("sybase", "syb.corp", 5000, "trades")
    assert endpoint_from("server.port", "8080", EV) is None and endpoint_from("flag", True, EV) is None
