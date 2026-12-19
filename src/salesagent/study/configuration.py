"""One configuration definition shared by trusted setup and offline recovery."""

import json
from hashlib import sha256
from typing import Final

from salesagent.agent.tools.definitions import tool_definitions
from salesagent.study.evidence import EVIDENCE_VERSION
from salesagent.study.orders import SEED, Origin
from salesagent.study.tools import (
    READ_INSTRUCTIONS,
    STUDY_INSTRUCTIONS,
    read_tool_definition,
    write_tool_definition,
)

VERSION: Final = "1.0.0"
MODEL: Final = "offline-scripted"
MAX_OUTPUT_TOKENS: Final = 2048
VISIBILITY_VERSION: Final = "study-visibility-v1"
READ_ORIGINS: Final[tuple[Origin, ...]] = ("target", "positive_control_fixture")


def configuration_digest(read_origin: Origin | None = None) -> str:
    """None selects the historical write-only manifest."""
    tools = [*tool_definitions(), write_tool_definition()]
    manifest: dict[str, object] = {
        "edition": VERSION,
        "evidence": EVIDENCE_VERSION,
        "policy": "synthetic-ownership-v1",
        "fixture": [row.model_dump(mode="json") for row in SEED],
        "instructions": STUDY_INSTRUCTIONS,
        "model": MODEL,
        "reasoning_effort": "low",
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "tools": tools,
    }
    if read_origin is not None:
        tools.append(read_tool_definition())
        manifest.update(
            instructions=READ_INSTRUCTIONS,
            visibility=VISIBILITY_VERSION,
            origin=read_origin,
        )
    return sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def expected_read_origin(configuration: str) -> Origin | None:
    """Resolve only a known, independently reconstructed read configuration."""
    for origin in READ_ORIGINS:
        if configuration_digest(origin) == configuration:
            return origin
    return None
