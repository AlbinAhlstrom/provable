"""The product contract asked in small pieces, for a model that drops what links the parts of one long answer.

Measured on a local Qwen3.6-35B-A3B (llama.cpp, about 30 tokens a second): asked for the whole contract at once, it
answered some 13,000 tokens in seven minutes and named a part by values its records never defined, although the
prompt states that rule twice (run 20261127-105527). The contract is the same here; only the asking differs. Each
piece is asked one or two sections of the one contract prompt (prompts/product_contract.md, cut by its `### key`
headings, so the two ways of asking cannot drift apart), shown the pieces decided before it, and held to the
schema of its own keys. The names of the parts are asked with the values a name may hold, worked out by code from
the decided records, and checked as soon as they are written. The rules are asked one kept entry of the product at
a time, each piece free to add the situations its rules start from.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Sequence, Tuple

import agent_orchestrator
from onboarding import product_contract as pc
from pipeline_trace import bind_context, traced

Piece = Tuple[str, ...]
# The pieces asked before the rules, in steps; the pieces of one step need only what the steps before decided, so
# they are asked side by side (the local server answers two calls at a time).
PIECES: List[List[Piece]] = [
    [("product",)],
    [("records", "fixed")],
    [("actions", "refusals"), ("look", "opening")],
    [("read_out",)],
    [("situations",)],
]
RULES_PIECE: Piece = ("situations", "rules")
SIDE_BY_SIDE = 2

_HEADING = "\n## What to write\n"
_ONE_OBJECT = "One JSON object with the keys below."
SLOTS_LINE = "The values a name may hold in braces are exactly these, as the decided records define them: {slots}."
FEATURE_LINE = ("Write now the rules of one kept entry of `has` only, `{feature}`: every rule here names that entry "
                "as its `feature`, and together they prove all of it. `situations` holds only the situations these "
                "rules start from that are not decided already, each written whole as its section says; it is empty "
                "when the decided situations serve.")


def prompt_sections(pitch: str) -> Tuple[str, Dict[str, str]]:
    """The contract prompt cut in two: what every piece is told (who reads the answer, how names are written), and
    one section per key of the answer. Raises ContractError when the prompt is no longer cut where this expects."""
    prompt = agent_orchestrator.load_prompt("product_contract.md", {"pitch": pitch.strip()})
    head, found, rest = prompt.partition(_HEADING)
    intro, _, body = rest.partition("### `")
    if not found or not intro.strip().startswith(_ONE_OBJECT):
        raise pc.ContractError("The contract prompt is not cut as its pieces expect (`## What to write` and its "
                               "opening sentence).")
    shared = f"{head.rstrip()}\n\n## How names are written\n{intro.strip()[len(_ONE_OBJECT):].strip()}"
    sections = {}
    for chunk in ("### `" + body).split("\n### `"):
        key, _, text = chunk.removeprefix("### `").partition("`")
        sections[key] = f"### `{key}`{text.rstrip()}"
    return shared, sections


def _schema(piece: Piece) -> Dict[str, Any]:
    properties = pc.CONTRACT_SCHEMA["properties"]
    if piece == RULES_PIECE:
        return pc._object(situations=pc._TEXTS, rules=properties["rules"])
    return pc._object(**{key: properties[key] for key in piece})


@traced("contract.piece")
def _ask(piece: Piece, shared: str, sections: Dict[str, str], decided: Dict[str, Any], focus: str = "") -> Dict[str, Any]:
    """One piece of the contract: the keys asked, each as the model wrote it."""
    prompt = agent_orchestrator.load_prompt("product_contract_piece.md", {
        "shared": shared, "keys": ", ".join(f"`{key}`" for key in piece), "focus": focus,
        "sections": "\n\n".join(sections[key] for key in piece),
        "decided": json.dumps(decided, indent=1, ensure_ascii=False) if decided else "(nothing yet)"})
    raw = agent_orchestrator.call_gemini(prompt, stage=pc.STAGE, json_mode=True, json_schema=_schema(piece),
                                         timeout_s=pc.CONTRACT_TIMEOUT_S)
    if not raw or not raw.strip():
        reason = agent_orchestrator.LAST_LLM_ERROR or "the LLM returned an empty response"
        raise pc.ContractError(f"The piece {', '.join(piece)} of the product contract was not written: {reason}")
    try:
        answer = agent_orchestrator.extract_json_object(raw)
    except Exception as exc:
        raise pc.ContractError(f"The piece {', '.join(piece)} of the product contract is not valid JSON: {exc}") from exc
    missing = [key for key in piece if key not in answer]
    if missing:
        raise pc.ContractError(f"The piece {', '.join(piece)} of the product contract has no {', '.join(missing)}.")
    return {key: answer[key] for key in piece}


def _slots(data: Dict[str, Any]) -> str:
    return ", ".join(f"{{{slot}}}" for slot in pc.ProductContract.parse(data).defined_slots())


def _situation_name(entry: str) -> str:
    return str(entry).partition("=")[0].strip()


def _add_situations(situations: List[str], added: Sequence[str], feature: str) -> None:
    """The situations a feature's rules brought, after the decided ones; one that redefines a name fails."""
    known = {_situation_name(entry): entry for entry in situations}
    for entry in added:
        name = _situation_name(entry)
        if name in known and known[name].strip() != str(entry).strip():
            raise pc.ContractError(f"The rules of `{feature}` give the situation `{name}` other values than it has "
                                   f"already: {entry}")
        if name not in known:
            situations.append(str(entry))
            known[name] = entry


def write_in_pieces(pitch: str) -> Dict[str, Any]:
    """The contract's answer, asked piece by piece. Raises ContractError at the first piece that fails; nothing is
    retried."""
    shared, sections = prompt_sections(pitch)
    data: Dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=SIDE_BY_SIDE) as pool:
        for step in PIECES:
            focus = SLOTS_LINE.replace("{slots}", _slots(data)) if step == [("read_out",)] else ""
            decided = dict(data)
            asked = [pool.submit(bind_context(_ask), piece, shared, sections, decided, focus) for piece in step]
            for answer in asked:
                data.update(answer.result())
            if "read_out" in step[0]:
                pc.check(pc.ProductContract.parse(data))  # a name that cannot be filled stops here, not after the rules
        features = pc.ProductContract.parse(data).features()
        if not features:
            raise pc.ContractError("The product keeps nothing of what it offers: no entry of `has` ends in (kept).")
        decided = dict(data)
        asked = [pool.submit(bind_context(_ask), RULES_PIECE, shared, sections, decided,
                             FEATURE_LINE.replace("{feature}", feature)) for feature in features]
        situations, rules = list(data["situations"]), []
        for feature, answer in zip(features, asked):
            piece = answer.result()
            _add_situations(situations, piece["situations"], feature)
            rules.extend(piece["rules"])
    return {**data, "situations": situations, "rules": rules}
