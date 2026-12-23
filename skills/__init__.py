"""Plugin skills directory; re-exports core.skills symbols for backward compatibility."""

from config import load_dotenv
from core.skills import (
    SkillCommandMeta,
    SkillMeta,
    SkillRegistry,
    ToolSpec,
    get_active_ui,
    set_active_ui,
)

__all__ = [
    "SkillCommandMeta",
    "SkillMeta",
    "SkillRegistry",
    "ToolSpec",
    "get_active_ui",
    "load_dotenv",
    "set_active_ui",
]
