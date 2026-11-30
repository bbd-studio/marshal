"""Shared rendering for dependency evidence and bounded review planning."""

import json


def versioned_import_guidance(candidates):
    return (
        "Pinned dependency import candidates. A required import is available in the prior "
        "dependency pin or another build profile and unavailable in the affected version. "
        "Confirm the import boundary and its operational impact. When present_members are listed, "
        "the affected version declares those names in the same module. Attribute a missing export "
        "only to the member shown as absent.\n"
        + json.dumps([item.model_dump() for item in candidates])
    )


def source_excerpt_guidance(source):
    location = f"{source.repository}@{source.revision}/{source.path}:{source.start_line}"
    return f"Pinned {source.role} source {location}\n{source.text}"


def dependency_context(candidates, sources):
    blocks = [versioned_import_guidance(candidates)] if candidates else []
    blocks.extend(source_excerpt_guidance(source) for source in sources)
    return "\n\n".join(blocks)
