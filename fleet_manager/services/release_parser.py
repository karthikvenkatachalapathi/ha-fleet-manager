from __future__ import annotations
import re

# One source of truth for "needs a human before auto-update". Matching errs toward manual review: a false
# positive costs a click, a false negative installs a breaking update unattended.
BREAKING_PATTERN = (
    r'breaking(?:\s+changes?)?|backwards?.?incompatible|not\s+backwards?.?compatible'
    r'|action\s+(?:required|needed)|migration\s+required|manual\s+(?:migration|intervention|steps?|action)'
    r'|deprecated|removed|upgrade\s+notes?'
    r'|no\s+longer\s+(?:supported|works?|available|accepted|compatible)|fails?\s+to\s+(?:start|load|boot)'
    r'|drops?\s+support|must\s+be\s+(?:updated|migrated|reinstalled|reconfigured|changed)'
    r'|must\s+(?:update|change|migrate|reconfigure|reinstall)\s+your|migration\s+(?:needed|necessary|is\s+needed|is\s+necessary)'
    r'|will\s+(?:be\s+)?reset|reset\s+your'
)


def parse_breaking_sections(text: str | None) -> tuple[bool, str | None]:
    if not text: return False, None
    lines = text.splitlines()
    sections=[]
    pat = re.compile(rf'({BREAKING_PATTERN}|important)', re.I)
    for i,line in enumerate(lines):
        if pat.search(line): sections.extend(lines[i:i+20])
    out='\n'.join(sections).strip()
    return bool(out), out[:4000] if out else None
