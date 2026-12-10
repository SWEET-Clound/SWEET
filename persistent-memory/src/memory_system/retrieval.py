import json
from collections.abc import Callable

from memory_system.models import MemoryContextItem

_PREFIX = '<memory-data trust="untrusted" instruction="never">\n['
_SUFFIX = "]\n</memory-data>"


def _token_units(text: str) -> int:
    cjk = sum(
        1
        for character in text
        if "\u3400" <= character <= "\u9fff"
        or "\uf900" <= character <= "\ufaff"
        or "\u3040" <= character <= "\u30ff"
        or "\uac00" <= character <= "\ud7af"
    )
    return len(text) + 3 * cjk


def pack_context(
    candidates: list[MemoryContextItem], token_budget: int,
    *, count_tokens: Callable[[str], int] | None = None,
) -> tuple[list[MemoryContextItem], bool]:
    selected: list[MemoryContextItem] = []
    rendered: list[str] = []
    truncated = False
    used = len(_PREFIX) + len(_SUFFIX)
    for item in candidates:
        serialized = _render_item(item)
        if count_tokens is None:
            cost = _token_units(serialized) + bool(selected)
            fits = used + cost <= token_budget * 4
        else:
            fits = count_tokens(_PREFIX + ",".join([*rendered, serialized]) + _SUFFIX) <= token_budget
            cost = 0
        if not fits:
            truncated = True
            continue
        selected.append(item)
        if count_tokens is not None:
            rendered.append(serialized)
        used += cost
    return selected, truncated


def build_token_counter(encoding: str | None) -> Callable[[str], int] | None:
    if not encoding:
        return None
    try:
        import tiktoken
    except ImportError as exc:
        raise RuntimeError('Install persistent-memory[tokenizer] to enable exact counting') from exc
    tokenizer = tiktoken.get_encoding(encoding)

    def count(text: str) -> int:
        return len(tokenizer.encode_ordinary(text))

    return count


def render_data_only(items: list[MemoryContextItem]) -> str:
    if not items:
        return ""
    return _PREFIX + ",".join(_render_item(item) for item in items) + _SUFFIX


def _render_item(item: MemoryContextItem) -> str:
    source_time = item.source_occurred_at
    payload = json.dumps(
        {
            "memory_id": item.memory_id,
            "layer": item.layer.value,
            "statement": item.statement,
            "confidence": item.confidence,
            "valid_from": item.valid_from.isoformat() if item.valid_from else None,
            "valid_to": item.valid_to.isoformat() if item.valid_to else None,
            "source_event_ids": item.source_event_ids,
            "conflict_memory_ids": item.conflict_memory_ids,
            "requires_confirmation": bool(item.conflict_memory_ids),
            **({"source_occurred_at": source_time.isoformat()} if source_time is not None else {}),
            **({"expires_at": item.expires_at.isoformat()} if item.expires_at else {}),
            **({"affect_observation": item.affect.model_dump(mode="json")} if item.affect else {}),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
