"""Schema-derived metadata skeletons for the API."""

import copy
import functools
import os

from flask import current_app
from linkml_runtime.utils.schemaview import SchemaView

ROOT_CLASS = "SimulationMetadata"
# Filled in by extraction at submission, not by the user
EXCLUDED_FIELDS = {"files"}


@functools.lru_cache(maxsize=4)
def _skeleton(schema_path):
    view = SchemaView(schema_path)

    def build(class_name, seen):
        fields = {}
        for slot in view.class_induced_slots(class_name):
            if slot.name in EXCLUDED_FIELDS:
                continue
            nested = (
                slot.range
                if slot.range in view.all_classes() and slot.range not in seen
                else None
            )
            value = build(nested, seen + (nested,)) if nested else None
            if slot.multivalued:
                # One example entry shows the fields of a list item
                value = [value] if isinstance(value, dict) else []
            fields[slot.name] = value
        return fields

    return build(ROOT_CLASS, (ROOT_CLASS,))


def build_skeleton(schema_path=None):
    """Return every schema field with empty values, or ``{}`` if unavailable."""
    schema_path = (
        current_app.config["BIOSIM_SCHEMA_PATH"] if schema_path is None else schema_path
    )
    if not schema_path or not (
        schema_path.startswith("http") or os.path.exists(schema_path)
    ):
        return {}
    try:
        return copy.deepcopy(_skeleton(schema_path))
    except Exception:
        current_app.logger.warning("Could not build metadata skeleton", exc_info=True)
        return {}


def fill_empty(skeleton, metadata):
    """Overlay ``metadata`` on ``skeleton``; existing values always win."""
    if isinstance(skeleton, dict) and isinstance(metadata, dict):
        merged = {
            key: (
                fill_empty(value, metadata[key])
                if key in metadata
                else copy.deepcopy(value)
            )
            for key, value in skeleton.items()
        }
        merged.update((k, v) for k, v in metadata.items() if k not in skeleton)
        return merged
    if isinstance(skeleton, list) and isinstance(metadata, list):
        if skeleton and metadata:
            return [fill_empty(skeleton[0], item) for item in metadata]
        return metadata or copy.deepcopy(skeleton)
    return skeleton if metadata is None else metadata


def prune_empty(value):
    """Drop ``None``, empty strings and empty containers recursively."""
    if isinstance(value, dict):
        pruned = {key: prune_empty(item) for key, item in value.items()}
        return {key: item for key, item in pruned.items() if not is_empty(item)}
    if isinstance(value, list):
        pruned = [prune_empty(item) for item in value]
        return [item for item in pruned if not is_empty(item)]
    return value


def is_empty(value):
    return value is None or value == "" or value == {} or value == []
