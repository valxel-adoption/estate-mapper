"""Valxel Estate Mapper: reads an existing estate's repos and runtime, and records what each part does, with evidence.

Pipeline (Phase 1 plan, section C): plan units from a commit (C1), extract facts per unit (C2),
validate them against the code (C3), reduce per component and join across the estate (C4).
The overview document and the adoption gate (C5) live in the Valxel SDLC tool, which calls this
service through its jobs API and its MCP query tools.
"""

__version__ = "0.1.0"

# Bumped whenever the extract schema, the prompt or a parser pack changes meaning, so cached
# extracts made under an older version are redone rather than trusted.
SCHEMA_VERSION = "2"  # 2: capabilities in the extract
PROMPT_VERSION = "2"  # 2: capabilities, and lessons from owners' corrections
PARSER_VERSION = "3"  # 3: C#, PL/SQL and T-SQL; table access, auth, schedules
