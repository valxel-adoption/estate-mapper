"""Parser packs: deterministic facts per file, by language."""

from __future__ import annotations

import logging

from ..models import UnitFacts
from .base import ParserPack
from .common import contract_facts, is_contract_file
from .config import config_facts, is_config_file, wsdl_services
from .csharp import CSharpPack
from .go import GoPack
from .java import JavaPack
from .python import PythonPack
from .sdk import sdk_facts
from .sqlcode import SqlPack
from .typescript import TypeScriptPack

log = logging.getLogger(__name__)

PACKS: dict[str, ParserPack] = {}
for _pack in (JavaPack(), TypeScriptPack(), PythonPack(), GoPack(), CSharpPack(), SqlPack()):
    for _lang in _pack.languages:
        PACKS[_lang] = _pack


def facts_for(path: str, language: str, source: bytes) -> UnitFacts:
    """Facts for one source file. A file the grammar can't handle yields no facts, never an error:
    the map stage still reads it, and validation simply has nothing to compare against."""
    pack = PACKS.get(language)
    facts = UnitFacts()
    if pack is not None:
        try:
            facts = pack.facts(path, source)
        except Exception:  # a grammar edge case must not stop a whole job
            log.warning("parser pack %s failed on %s", language, path, exc_info=True)
            facts.parse_errors.append(path)
    facts.extend(sdk_facts(path, language, source))
    return facts


__all__ = [
    "PACKS",
    "facts_for",
    "contract_facts",
    "is_contract_file",
    "config_facts",
    "is_config_file",
    "wsdl_services",
]
