"""PL/SQL and T-SQL: the procedures, functions and packages a database schema offers, the procedures
it calls, the tables it reads and writes, and what it reaches outside the database (database links
and linked servers, UTL_HTTP and APEX web service calls, UTL_SMTP mail, UTL_FILE, Oracle Advanced
Queuing).

There is no reliable open grammar for either dialect, so this pack reads the text with comments and
string contents blanked out, and favours precision: an UPDATE must have its SET, a FROM followed by
a parenthesis is a function, and a dotted call whose first part is a local variable is a method on
that variable, not a procedure."""

from __future__ import annotations

import re

from ..models import Client, Entity, Evidence, Procedure, Schedule, SdkUse, Topic, UnitFacts

# Strings, comments, and SQL*Plus remarks and prompts (free text, often with apostrophes).
_LEXEMES = re.compile(
    r"^[ \t]*(?:REM|REMARK|PROMPT)\b[^\n]*|[Nn]?'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.S | re.M | re.I
)
_PART = r'(?:"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$#]*)'
_NAME = rf"{_PART}(?:\s*\.\s*{_PART})*"

_DEFINE = re.compile(
    r"\b(?:CREATE(?:\s+OR\s+(?:REPLACE|ALTER))?|ALTER)\s+(?:(?:NON)?EDITIONABLE\s+)?"
    rf"(PACKAGE\s+BODY|PACKAGE|PROCEDURE|PROC|FUNCTION|TRIGGER|VIEW)\s+({_NAME})",
    re.I,
)
_MEMBER = re.compile(r"\b(?:PROCEDURE|FUNCTION)\s+([A-Za-z_][\w$#]*)", re.I)
_TRIGGER_ON = re.compile(rf"\bON\s+({_NAME})", re.I)

_DML = re.compile(
    rf"\b(INSERT\s+INTO|MERGE\s+INTO|UPDATE|DELETE\s+FROM|DELETE|TRUNCATE\s+TABLE|FROM|JOIN)\s+({_NAME})(\s*@\s*[\w$#.]+)?",
    re.I,
)
_NOT_TABLES = {
    "as", "bulk", "collect", "cursor", "dual", "from", "into", "lateral", "nested", "of", "on", "or", "returning",
    "select", "set", "table", "the", "unnest", "values", "where", "with",
}  # fmt: skip
_IN_FUNCTION = re.compile(r"\b(?:EXTRACT|TRIM|SUBSTRING|OVERLAY|POSITION)\s*\([^()]*$", re.I)
# Oracle's data dictionary and dynamic views, SQL Server's catalog views: the database's own, not the app's.
_DICTIONARY = re.compile(
    r"^(all_|dba_|user_|cdb_|v\$|gv\$|x\$|xdb\$|sys\.|information_schema|database_properties$|resource_view$|path_view$)",
    re.I,
)
_CTE = re.compile(r"(?:\bWITH|,)\s*([A-Za-z_][\w$#]*)\s+AS\s*\(", re.I)

_CALL = re.compile(r"\b([A-Za-z_][\w$#]*(?:\s*\.\s*[A-Za-z_][\w$#]*){1,2})\s*\(")
_EXEC = re.compile(rf"\bEXEC(?:UTE)?\s+(?:@[\w$#]+\s*=\s*)?({_NAME})", re.I)
# Oracle's own packages and object types, and system schemas.
_BUILTIN = re.compile(
    r"^(dbms_|utl_|apex_|owa|htp$|htf$|sys$|standard$|ctx_|ora_|wwv_|xmltype$|json_|mdsys$|ctxsys$|xdb$|ordsys$|public$)",
    re.I,
)
_COLLECTION_METHODS = {"extend", "delete", "exists", "trim", "count", "first", "last", "next", "prior", "limit"}
_NOT_PROCS = {"immediate", "sp_executesql", "on"}  # EXECUTE IMMEDIATE, GRANT EXECUTE ON
# A dotted name with a parenthesis after these words is a definition or a table, not a call.
_NOT_CALLERS = {"procedure", "function", "package", "body", "trigger", "view", "on", "into", "from", "join", "update",
                "table", "references", "type", "index"}  # fmt: skip
# Local variables and parameters: a name followed by a type, then := ; DEFAULT , or ).
_DECLARED = re.compile(
    r"\b([A-Za-z_][\w$#]*)\s+(?:(?:IN\s+OUT|IN|OUT)\s+(?:NOCOPY\s+)?)?(?:CONSTANT\s+)?"
    r"[A-Za-z_][\w$#.]*(?:%(?:ROW)?TYPE)?\s*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?\s*(?::=|;|DEFAULT\b|,|\))",
    re.I,
)

_HTTP = re.compile(
    r"\b(?:UTL_HTTP\s*\.\s*(?:BEGIN_REQUEST|REQUEST_PIECES|REQUEST)|APEX_WEB_SERVICE\s*\.\s*MAKE_REST_REQUEST(?:_B)?)"
    r"\s*\(\s*(?:\w+\s*=>\s*)?'([^']+)'",
    re.I,
)
_AQ = re.compile(r"\bDBMS_AQ\s*\.\s*(ENQUEUE|DEQUEUE)\s*\(\s*(?:queue_name\s*=>\s*)?'([^']+)'", re.I)
_SCHEDULER = re.compile(r"\bDBMS_SCHEDULER\s*\.\s*CREATE_JOB\s*\((.*?)\)\s*;", re.I | re.S)
_DBMS_JOB = re.compile(r"\bDBMS_JOB\s*\.\s*SUBMIT\s*\((.*?)\)\s*;", re.I | re.S)
_PACKAGES_OUT = {"utl_smtp": ("smtp", "mail"), "utl_mail": ("smtp", "mail"), "utl_file": ("utl-file", "file")}
_PACKAGE_USE = re.compile(r"\b(UTL_SMTP|UTL_MAIL|UTL_FILE)\s*\.", re.I)


def _blank(s: str) -> str:
    return re.sub(r"[^\n]", " ", s)


def _prepare(source: str) -> tuple[str, str]:
    """The source with comments blanked (strings kept), and with string contents blanked too. Both
    keep every character's position, so a match's offset is its offset in the file."""

    def is_string(s: str) -> bool:
        return s[0] == "'" or (s[0] in "Nn" and s[1:2] == "'")

    def code(m: re.Match[str]) -> str:
        return m.group(0) if is_string(m.group(0)) else _blank(m.group(0))

    def masked(m: re.Match[str]) -> str:
        s = m.group(0)
        if is_string(s):
            q = s.index("'")
            return s[: q + 1] + _blank(s[q + 1 : -1]) + "'"
        return _blank(s)

    return _LEXEMES.sub(code, source), _LEXEMES.sub(masked, source)


def _name(raw: str) -> str:
    return ".".join(p.strip().strip('[]"').lower() for p in raw.split("."))


class _File:
    def __init__(self, path: str, source: str):
        self.path, self.source = path, source
        self.lines = source.splitlines()

    def ev(self, offset: int) -> Evidence:
        line = self.source.count("\n", 0, offset) + 1
        quote = self.lines[line - 1].strip()[:160] if line <= len(self.lines) else ""
        return Evidence(path=self.path, line=line, quote=quote or None)


def _previous_word(text: str, offset: int) -> str:
    m = re.search(r"([A-Za-z_]+)\s*$", text[:offset])
    return m.group(1).lower() if m else ""


def _definitions(f: _File, masked: str, facts: UnitFacts) -> None:
    defs = list(_DEFINE.finditer(masked))
    seen: set[str] = set()
    for i, m in enumerate(defs):
        kind = re.sub(r"\s+", " ", m.group(1)).upper()
        name = _name(m.group(2))
        end = defs[i + 1].start() if i + 1 < len(defs) else len(masked)
        body = masked[m.end() : end]
        names: list[tuple[str, int]] = []
        if kind.startswith("PACKAGE"):
            names = [(f"{name}.{mm.group(1).lower()}", m.end() + mm.start()) for mm in _MEMBER.finditer(body)]
        elif kind in ("PROCEDURE", "PROC", "FUNCTION"):
            names = [(name, m.start())]
        elif kind == "TRIGGER":
            on = _TRIGGER_ON.search(body)
            if on:
                table = _name(on.group(1)).rsplit(".", 1)[-1]
                facts.entities.append(Entity(name=table, table=table, evidence=f.ev(m.end() + on.start())))
        for proc, offset in names:
            if proc not in seen:
                seen.add(proc)
                facts.procedures.append(Procedure(name=proc, evidence=f.ev(offset)))


def _tables(f: _File, masked: str, facts: UnitFacts) -> None:
    ctes = {m.group(1).lower() for m in _CTE.finditer(masked)}
    seen = {(e.table, e.access) for e in facts.entities}
    for m in _DML.finditer(masked):
        verb = re.sub(r"\s+", " ", m.group(1)).upper()
        after = masked[m.end() : m.end() + 40]
        if verb in ("FROM", "JOIN") and re.match(r"\s*\(", after):
            continue  # a table function
        if verb == "FROM" and _IN_FUNCTION.search(masked[max(0, m.start() - 60) : m.start()]):
            continue  # EXTRACT(YEAR FROM d), TRIM(LEADING '0' FROM s)
        if verb == "UPDATE" and not re.match(r"\s+(?:[A-Za-z_][\w$#]*\s+)?SET\b", after, re.I):
            continue  # FOR UPDATE, BEFORE UPDATE OF ..., UPDATE in a trigger's events
        if verb in ("UPDATE", "DELETE") and _previous_word(masked, m.start()) in (
            "for",
            "or",
            "before",
            "after",
            "of",
            "on",
        ):
            continue
        parts = _name(m.group(2)).split(".")
        table = parts[-1]
        if table in _NOT_TABLES or table in ctes or _DICTIONARY.match(table) or _BUILTIN.match(parts[0]):
            continue
        if verb == "FROM" and re.match(r"\s*REVOKE\b", masked[masked.rfind(";", 0, m.start()) + 1 : m.start()], re.I):
            continue  # REVOKE ... FROM a user
        link = m.group(3)
        if link or len(parts) == 4:  # Oracle table@dblink, or a T-SQL four-part name on a linked server
            remote = link.strip().lstrip("@").strip().lower() if link else parts[0]
            facts.sdk_uses.append(SdkUse(system=f"dblink:{remote}", kind="database", evidence=f.ev(m.start())))
            continue
        access = "read" if verb in ("FROM", "JOIN") else "write"
        if (table, access) not in seen:
            seen.add((table, access))
            facts.entities.append(Entity(name=table, table=table, access=access, evidence=f.ev(m.start(2))))


def _calls(f: _File, masked: str, facts: UnitFacts) -> None:
    local = {m.group(1).lower() for m in _DECLARED.finditer(masked)}
    own = {p.name for p in facts.procedures}
    seen: set[str] = set()

    def add(target: str, offset: int) -> None:
        if target in seen or target in own or target in _NOT_PROCS:
            return
        seen.add(target)
        facts.clients.append(Client(kind="procedure", target=target, evidence=f.ev(offset)))

    for m in _CALL.finditer(masked):
        parts = _name(re.sub(r"\s+", "", m.group(1))).split(".")
        if _BUILTIN.match(parts[0]) or parts[0] in local or parts[-1] in _COLLECTION_METHODS:
            continue
        if masked.startswith("(+)", m.end() - 1):
            continue  # an Oracle outer join: co.country_id(+)
        if _previous_word(masked, m.start()) in _NOT_CALLERS:
            continue
        add(".".join(parts), m.start())
    for m in _EXEC.finditer(masked):
        target = _name(m.group(1))
        if target.rsplit(".", 1)[-1].startswith(("sp_", "xp_")) or _BUILTIN.match(target.split(".", 1)[0]):
            continue  # system procedures, and Oracle's EXECUTE IMMEDIATE
        add(target, m.start())


def _outside(f: _File, code: str, facts: UnitFacts) -> None:
    for m in _HTTP.finditer(code):
        facts.clients.append(Client(kind="http", target=m.group(1), evidence=f.ev(m.start())))
    for m in _AQ.finditer(code):
        direction = "produce" if m.group(1).upper() == "ENQUEUE" else "consume"
        facts.topics.append(Topic(name=m.group(2), direction=direction, system="oracle-aq", evidence=f.ev(m.start())))
    for m in _SCHEDULER.finditer(code):
        args = m.group(1)
        name = re.search(r"job_name\s*=>\s*'([^']+)'", args, re.I)
        every = re.search(r"repeat_interval\s*=>\s*'([^']+)'", args, re.I)
        what = re.search(r"job_action\s*=>\s*'([^']+)'", args, re.I)
        facts.schedules.append(
            Schedule(
                name=(name.group(1) if name else what.group(1) if what else "scheduler job").lower(),
                trigger=every.group(1) if every else "once",
                evidence=f.ev(m.start()),
            )
        )
    for m in _DBMS_JOB.finditer(code):
        strings = re.findall(r"'((?:[^']|'')*)'", m.group(1))
        facts.schedules.append(
            Schedule(
                name=(strings[0] if strings else "dbms_job").strip().rstrip(";").lower()[:120],
                trigger=f"interval {strings[-1]}" if len(strings) > 1 else "once",
                evidence=f.ev(m.start()),
            )
        )
    used: set[str] = set()
    for m in _PACKAGE_USE.finditer(code):
        system, kind = _PACKAGES_OUT[m.group(1).lower()]
        if system not in used:
            used.add(system)
            facts.sdk_uses.append(SdkUse(system=system, kind=kind, evidence=f.ev(m.start())))


class SqlPack:
    languages = ("sql",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        text = source.decode("utf-8", "replace")
        code, masked = _prepare(text)
        f = _File(path, text)
        facts = UnitFacts()
        _definitions(f, masked, facts)
        _tables(f, masked, facts)
        _calls(f, masked, facts)
        _outside(f, code, facts)
        return facts
