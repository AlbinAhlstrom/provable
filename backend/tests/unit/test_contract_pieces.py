"""The product contract asked in small pieces, for a model that drops what links the parts of one long answer.

Measured on a local Qwen3.6-35B-A3B: asked for the whole contract at once (some 13,000 tokens), it named a part by
values its records never defined, although the prompt states that rule twice. The pieces ask the same prompt's
sections one or two at a time, each shown what is decided already, and give back the same contract.
"""
import copy
import json
import threading

import pytest

import agent_orchestrator
import llm_provider
from onboarding import contract_pieces
from onboarding import product_contract as pc
from tests.unit.test_product_contract import CONTRACT

PITCH = "A table booking page"


def _pieced_contract() -> dict:
    """The table-booking contract with two kept entries, each proved by rules of its own."""
    contract = copy.deepcopy(CONTRACT)
    contract["product"]["has"] = ["Pick a table (kept)", "Party size (kept)", "Gift cards (left out: payment)"]
    features = ["Pick a table", "Party size", "Pick a table"]
    for rule, feature in zip(contract["rules"], features):
        rule["feature"] = feature
    return contract


class _Model:
    """Answers each piece from one contract, by the keys its schema asks for, and records every call."""

    def __init__(self, contract: dict, extra_situations: dict = None):
        self.contract, self.extra = contract, extra_situations or {}
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, prompt, stage="general", **options):
        keys = tuple(options["json_schema"]["properties"])
        with self._lock:
            self.calls.append((keys, prompt, stage, options))
        if keys == ("situations", "rules"):
            feature = next(f for f in ("Pick a table", "Party size") if f"`{f}`" in prompt)
            rules = [r for r in self.contract["rules"] if r["feature"] == feature]
            return json.dumps({"situations": self.extra.get(feature, []), "rules": rules})
        return json.dumps({key: self.contract[key] for key in keys})


@pytest.fixture
def small_asks(monkeypatch):
    for name in ("LLM_MODEL_PRODUCT_CONTRACT", "LOCAL_LLM_MODEL", "LOCAL_LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "local")


def test_a_model_on_small_asks_writes_the_contract_in_pieces(small_asks, monkeypatch):
    """Verify the contract is asked a few sections at a time and comes back whole.

    id: TST-CONTRACT-PIECES
    Given: The local provider, whose model is asked in small pieces, and a model that answers each piece
    When: The contract of a pitch is written
    Then: The product is asked first, then the records, then the actions and the look side by side, the names the
          parts are read out by, the situations and the rules of each kept entry; each call carries the pitch,
          its own sections of the contract prompt and what is decided already, and the pieces make the same contract
    """
    expected = _pieced_contract()
    model = _Model(expected)
    monkeypatch.setattr(agent_orchestrator, "call_gemini", model)

    contract = pc.write_product_contract(PITCH)

    asked = [keys for keys, *_ in model.calls]
    assert asked[:2] == [("product",), ("records", "fixed")]
    assert sorted(asked[2:4]) == [("actions", "refusals"), ("look", "opening")]
    assert asked[4:6] == [("read_out",), ("situations",)]
    assert asked[6:] == [("situations", "rules")] * 2
    for keys, prompt, stage, options in model.calls:
        assert stage == pc.STAGE and f'"{PITCH}"' in prompt
        assert all(f"### `{key}`" in prompt for key in keys)
        assert all(f"### `{key}`" not in prompt for key in pc.CONTRACT_SCHEMA["properties"] if key not in keys)
        assert set(options["json_schema"]["required"]) == set(keys)
    records_prompt = model.calls[1][1]
    assert '"Table Booking"' in records_prompt and '"opening"' not in records_prompt  # what is decided, no more
    rules_prompt = model.calls[-1][1]
    assert all(f'"{key}"' in rules_prompt for key in ("records", "actions", "read_out", "look", "situations"))

    assert [rule.title for rule in contract.rules] == ["A booking holds its table", "Book button waits for a table",
                                                       "No more than eight guests"]  # in the order of `has`
    whole = pc.ProductContract.from_dict(expected)
    assert (contract.read_out, contract.situations, contract.records) == (whole.read_out, whole.situations,
                                                                          whole.records)


def test_the_names_of_parts_are_asked_with_the_values_they_may_hold(small_asks, monkeypatch):
    """Verify the writer of the part names is told which values a name can hold, worked out from the records.

    id: TST-CONTRACT-PIECES-SLOTS
    Given: Decided records with fields, a part's fields, a field's wordings, a shown value and a refusal
    When: The piece that names the parts is asked
    Then: Its prompt lists every value a name may hold in braces, and none that the records do not define
    """
    model = _Model(_pieced_contract())
    monkeypatch.setattr(agent_orchestrator, "call_gemini", model)
    pc.write_product_contract(PITCH)

    prompt = next(prompt for keys, prompt, *_ in model.calls if keys == ("read_out",))
    listed = contract_pieces.SLOTS_LINE.split("{slots}")[0]
    line = next(line for line in prompt.splitlines() if line.startswith(listed))
    for slot in ("{number}", "{status wording}", "{dish}", "{price}", "{ends_at}", "{sentence}", "{guests}"):
        assert slot in line
    assert "{row}" not in line


def test_a_name_that_holds_an_undefined_value_fails_before_the_rules_are_asked(small_asks, monkeypatch):
    """Verify the pieces stop at the piece that went wrong.

    id: TST-CONTRACT-PIECES-EARLY
    Given: A model that names a part by a value the decided records define nowhere
    When: The contract is written
    Then: It fails by that part and value right after the names are asked; no situation or rule is asked
    """
    contract = _pieced_contract()
    contract["read_out"].append("Cell · gridcell · \"cell {row} {column}\"")
    model = _Model(contract)
    monkeypatch.setattr(agent_orchestrator, "call_gemini", model)

    with pytest.raises(pc.ContractError, match=r"Cell · gridcell.*\{row\}"):
        pc.write_product_contract(PITCH)
    assert [keys for keys, *_ in model.calls][-1] == ("read_out",)


def test_the_rules_of_an_entry_may_bring_a_situation_of_their_own(small_asks, monkeypatch):
    """Verify a situation a feature's rules need is added once, and one that redefines another fails.

    id: TST-CONTRACT-PIECES-SITUATIONS
    Given: The rules of one entry that bring a new situation, then rules that bring a decided situation's name with
           other values
    When: The contract is written
    Then: The new situation is added after the decided ones; the redefined one fails by its name
    """
    added = "party_of_eight = as two_tables_free, and a guest has typed 8"
    model = _Model(_pieced_contract(), {"Party size": [added]})
    monkeypatch.setattr(agent_orchestrator, "call_gemini", model)
    assert pc.write_product_contract(PITCH).situations == CONTRACT["situations"] + [added]

    redefined = "two_tables_free = three tables and nobody has booked"
    monkeypatch.setattr(agent_orchestrator, "call_gemini", _Model(_pieced_contract(), {"Party size": [redefined]}))
    with pytest.raises(pc.ContractError, match="two_tables_free"):
        pc.write_product_contract(PITCH)


def test_a_piece_that_is_not_delivered_fails_with_the_reason(small_asks, monkeypatch):
    """Verify a piece the provider did not answer stops the contract with the provider's reason, once.

    id: TST-CONTRACT-PIECES-FAILS
    Given: A provider that answers nothing
    When: The contract is written
    Then: It fails with the provider's reason after the one call, and nothing is retried
    """
    calls = []

    def times_out(prompt, stage="general", **options):
        calls.append(1)
        agent_orchestrator.LAST_LLM_ERROR = "APITimeoutError: timed out"  # set on the calling thread, as the client does
        return ""

    monkeypatch.setattr(agent_orchestrator, "call_gemini", times_out)
    with pytest.raises(pc.ContractError, match="APITimeoutError"):
        pc.write_product_contract(PITCH)
    assert len(calls) == 1


def test_every_section_of_the_contract_prompt_is_found():
    """Verify the pieces are cut from the one contract prompt, so the two ways of asking cannot drift apart.

    id: TST-CONTRACT-PIECES-SECTIONS
    Given: The contract prompt
    When: It is cut into the part every piece shares and one section per key
    Then: There is a section for every key of the contract's schema, and the shared part holds the pitch
    """
    shared, sections = contract_pieces.prompt_sections(PITCH)
    assert set(sections) == set(pc.CONTRACT_SCHEMA["properties"])
    assert f'"{PITCH}"' in shared and "### `" not in shared
    asked_before_the_rules = [key for step in contract_pieces.PIECES for piece in step for key in piece]
    assert sorted(asked_before_the_rules) == sorted(set(pc.CONTRACT_SCHEMA["properties"]) - {"rules"})


def test_only_the_local_provider_asks_in_small_pieces(monkeypatch):
    for name, small in (("local", True), ("anthropic", False), ("gemini", False)):
        monkeypatch.setenv("LLM_PROVIDER", name)
        assert llm_provider.connection(pc.STAGE).small_asks is small
