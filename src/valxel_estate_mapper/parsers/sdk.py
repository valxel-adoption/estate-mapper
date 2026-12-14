"""Vendor SDKs and protocol libraries that reach systems outside the estate, found from imports.

An import says the code talks to that system; which account, bucket or endpoint it uses usually
lives in config. Each system is reported once per file, at its first import."""

from __future__ import annotations

import re

from ..models import Evidence, SdkUse, UnitFacts

# (pattern on an import line, system or a template using group 1, kind)
_RULES: dict[str, list[tuple[re.Pattern[str], str, str]]] = {}


def _rule(langs: tuple[str, ...], pattern: str, system: str, kind: str = "sdk") -> None:
    for lang in langs:
        _RULES.setdefault(lang, []).append((re.compile(pattern), system, kind))


JAVA = ("java",)
PY = ("python",)
JS = ("typescript", "javascript")
GO = ("go",)

_rule(JAVA, r"import\s+(?:static\s+)?com\.amazonaws\.services\.(\w+)", "aws-{0}")
_rule(JAVA, r"import\s+(?:static\s+)?software\.amazon\.awssdk\.services\.(\w+)", "aws-{0}")
_rule(JAVA, r"import\s+(?:static\s+)?com\.google\.cloud\.(\w+)", "gcp-{0}")
_rule(JAVA, r"import\s+(?:static\s+)?com\.azure\.(?:storage\.)?(\w+)", "azure-{0}")
_rule(JAVA, r"import\s+(?:static\s+)?com\.stripe\b", "stripe")
_rule(JAVA, r"import\s+(?:static\s+)?com\.braintreegateway\b", "braintree")
_rule(JAVA, r"import\s+(?:static\s+)?com\.paypal\b", "paypal")
_rule(JAVA, r"import\s+(?:static\s+)?net\.authorize\b", "authorize-net")
_rule(JAVA, r"import\s+(?:static\s+)?com\.adyen\b", "adyen")
_rule(JAVA, r"import\s+(?:static\s+)?com\.twilio\b", "twilio")
_rule(JAVA, r"import\s+(?:static\s+)?com\.sendgrid\b", "sendgrid")
_rule(JAVA, r"import\s+(?:static\s+)?com\.(?:sforce|salesforce)\b", "salesforce")
_rule(JAVA, r"import\s+(?:static\s+)?com\.okta\b", "okta")
_rule(JAVA, r"import\s+(?:static\s+)?com\.ibm\.mq\b", "ibm-mq", "messaging")
_rule(JAVA, r"import\s+(?:static\s+)?com\.tibco\.tibjms\b", "tibco-ems", "messaging")
_rule(JAVA, r"import\s+(?:static\s+)?(?:javax|jakarta)\.mail\b", "smtp", "mail")
_rule(
    JAVA,
    r"import\s+(?:static\s+)?(?:com\.jcraft\.jsch|org\.apache\.sshd\.sftp|com\.hierynomus\.sshj)\b",
    "sftp",
    "file",
)
_rule(JAVA, r"import\s+(?:static\s+)?org\.apache\.commons\.net\.ftp\b", "ftp", "file")
_rule(
    JAVA,
    r"import\s+(?:static\s+)?(?:javax\.naming\.ldap|org\.springframework\.ldap|com\.unboundid\.ldap)\b",
    "ldap",
    "directory",
)
_rule(JAVA, r"import\s+(?:static\s+)?com\.ibm\.ctg\b", "cics", "sdk")  # CICS Transaction Gateway
_rule(JAVA, r"import\s+(?:static\s+)?com\.ibm\.as400\b", "ibm-i", "sdk")

_rule(PY, r"boto3\.(?:client|resource)\(\s*['\"]([\w-]+)['\"]", "aws-{0}")
_rule(PY, r"^\s*(?:from|import)\s+google\.cloud\.?(\w+)?", "gcp-{0}")
_rule(PY, r"^\s*(?:from|import)\s+azure\.(?:storage\.)?(\w+)", "azure-{0}")
_rule(PY, r"^\s*(?:from|import)\s+stripe\b", "stripe")
_rule(PY, r"^\s*(?:from|import)\s+braintree\b", "braintree")
_rule(PY, r"^\s*(?:from|import)\s+twilio\b", "twilio")
_rule(PY, r"^\s*(?:from|import)\s+sendgrid\b", "sendgrid")
_rule(PY, r"^\s*(?:from|import)\s+simple_salesforce\b", "salesforce")
_rule(PY, r"^\s*(?:from|import)\s+pymqi\b", "ibm-mq", "messaging")
_rule(PY, r"^\s*(?:from|import)\s+(?:smtplib|aiosmtplib)\b", "smtp", "mail")
_rule(PY, r"^\s*(?:from|import)\s+(?:paramiko|pysftp|asyncssh)\b", "sftp", "file")
_rule(PY, r"^\s*(?:from|import)\s+ftplib\b", "ftp", "file")
_rule(PY, r"^\s*(?:from|import)\s+(?:ldap3|ldap)\b", "ldap", "directory")

_rule(JS, r"""from\s+['"]@aws-sdk/client-([\w-]+)['"]|require\(\s*['"]@aws-sdk/client-([\w-]+)['"]""", "aws-{0}")
_rule(JS, r"""from\s+['"]@google-cloud/([\w-]+)['"]|require\(\s*['"]@google-cloud/([\w-]+)['"]""", "gcp-{0}")
_rule(JS, r"""from\s+['"]@azure/([\w-]+)['"]|require\(\s*['"]@azure/([\w-]+)['"]""", "azure-{0}")
_rule(JS, r"""['"]stripe['"]""", "stripe")
_rule(JS, r"""['"]braintree['"]""", "braintree")
_rule(JS, r"""['"]twilio['"]""", "twilio")
_rule(JS, r"""['"]@sendgrid/mail['"]""", "sendgrid")
_rule(JS, r"""['"]jsforce['"]""", "salesforce")
_rule(JS, r"""['"]nodemailer['"]""", "smtp", "mail")
_rule(JS, r"""['"](?:ssh2-sftp-client|ssh2)['"]""", "sftp", "file")
_rule(JS, r"""['"](?:basic-ftp|ftp)['"]""", "ftp", "file")
_rule(JS, r"""['"](?:ldapjs|ldapts)['"]""", "ldap", "directory")

_rule(GO, r'"github\.com/aws/aws-sdk-go(?:-v2)?/service/(\w+)', "aws-{0}")
_rule(GO, r'"cloud\.google\.com/go/(\w+)', "gcp-{0}")
_rule(GO, r'"github\.com/Azure/azure-sdk-for-go/sdk/(?:storage/)?(\w+)', "azure-{0}")
_rule(GO, r'"github\.com/stripe/stripe-go', "stripe")
_rule(GO, r'"github\.com/twilio/twilio-go', "twilio")
_rule(GO, r'"net/smtp"', "smtp", "mail")
_rule(GO, r'"github\.com/pkg/sftp"', "sftp", "file")
_rule(GO, r'"github\.com/jlaffaye/ftp"', "ftp", "file")
_rule(GO, r'"github\.com/go-ldap/ldap', "ldap", "directory")
_rule(GO, r'"github\.com/ibm-messaging/mq-golang', "ibm-mq", "messaging")


CS = ("csharp",)
_USING = r"^\s*using\s+(?:static\s+)?"
_rule(CS, _USING + r"Amazon\.(\w+)", "aws-{0}")
_rule(CS, _USING + r"Google\.Cloud\.(\w+)", "gcp-{0}")
_rule(CS, _USING + r"Azure\.(?:Storage\.)?(\w+)", "azure-{0}")
_rule(CS, _USING + r"Stripe\b", "stripe")
_rule(CS, _USING + r"Twilio\b", "twilio")
_rule(CS, _USING + r"SendGrid\b", "sendgrid")
_rule(CS, _USING + r"IBM\.WMQ\b", "ibm-mq", "messaging")
_rule(CS, _USING + r"(?:System\.Net\.Mail|MailKit)\b", "smtp", "mail")
_rule(CS, _USING + r"Renci\.SshNet\b", "sftp", "file")
_rule(CS, _USING + r"(?:System\.DirectoryServices|Novell\.Directory\.Ldap)\b", "ldap", "directory")

# Delivery readiness: feature flags and telemetry. Kept on the component, not as external systems.
_rule(JAVA, r"import\s+(?:static\s+)?com\.launchdarkly\b", "launchdarkly", "flags")
_rule(JAVA, r"import\s+(?:static\s+)?io\.getunleash\b", "unleash", "flags")
_rule(JAVA, r"import\s+(?:static\s+)?dev\.openfeature\b", "openfeature", "flags")
_rule(JAVA, r"import\s+(?:static\s+)?io\.flagsmith\b", "flagsmith", "flags")
_rule(JAVA, r"import\s+(?:static\s+)?io\.opentelemetry\b", "opentelemetry", "telemetry")
_rule(JAVA, r"import\s+(?:static\s+)?io\.micrometer\b", "micrometer", "telemetry")
_rule(JAVA, r"import\s+(?:static\s+)?(?:com\.newrelic|com\.dynatrace|datadog\.trace)\b", "apm-agent", "telemetry")
_rule(PY, r"^\s*(?:from|import)\s+(?:ldclient|launchdarkly)\b", "launchdarkly", "flags")
_rule(PY, r"^\s*(?:from|import)\s+(?:UnleashClient|unleash)\b", "unleash", "flags")
_rule(PY, r"^\s*(?:from|import)\s+openfeature\b", "openfeature", "flags")
_rule(PY, r"^\s*(?:from|import)\s+opentelemetry\b", "opentelemetry", "telemetry")
_rule(PY, r"^\s*(?:from|import)\s+prometheus_client\b", "prometheus", "telemetry")
_rule(
    JS,
    r"""['"](?:launchdarkly-node-server-sdk|@launchdarkly/[\w-]+|launchdarkly-js-client-sdk)['"]""",
    "launchdarkly",
    "flags",
)
_rule(JS, r"""['"](?:unleash-client|unleash-proxy-client)['"]""", "unleash", "flags")
_rule(JS, r"""['"]@openfeature/[\w-]+['"]""", "openfeature", "flags")
_rule(JS, r"""['"]@opentelemetry/[\w-]+['"]""", "opentelemetry", "telemetry")
_rule(JS, r"""['"]prom-client['"]""", "prometheus", "telemetry")
_rule(GO, r'"github\.com/launchdarkly/go-server-sdk', "launchdarkly", "flags")
_rule(GO, r'"github\.com/Unleash/unleash-client-go', "unleash", "flags")
_rule(GO, r'"github\.com/open-feature/go-sdk', "openfeature", "flags")
_rule(GO, r'"go\.opentelemetry\.io/', "opentelemetry", "telemetry")
_rule(GO, r'"github\.com/prometheus/client_golang', "prometheus", "telemetry")
_rule(CS, _USING + r"LaunchDarkly\b", "launchdarkly", "flags")
_rule(CS, _USING + r"Unleash\b", "unleash", "flags")
_rule(CS, _USING + r"OpenFeature\b", "openfeature", "flags")
_rule(CS, _USING + r"Microsoft\.FeatureManagement\b", "feature-management", "flags")
_rule(CS, _USING + r"OpenTelemetry\b", "opentelemetry", "telemetry")
_rule(CS, _USING + r"Microsoft\.ApplicationInsights\b", "application-insights", "telemetry")
_rule(CS, _USING + r"Prometheus\b", "prometheus", "telemetry")


def sdk_facts(path: str, language: str, source: bytes) -> UnitFacts:
    facts = UnitFacts()
    rules = _RULES.get(language)
    if not rules:
        return facts
    seen: set[str] = set()
    for lineno, line in enumerate(source.decode("utf-8", "replace").splitlines()[:3000], start=1):
        if len(line) > 400:
            continue
        for pattern, system, kind in rules:
            m = pattern.search(line)
            if not m:
                continue
            group = next((g for g in m.groups() if g), None) if m.groups() else None
            name = system.format((group or "").lower().replace("_", "-")).rstrip("-")
            if name and name not in seen:
                seen.add(name)
                facts.sdk_uses.append(
                    SdkUse(system=name, kind=kind, evidence=Evidence(path=path, line=lineno, quote=line.strip()[:200]))
                )
    return facts
