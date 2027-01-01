from guidance_orchestration.prompts import load_prompt


def test_prompts_load_with_schema_and_version() -> None:
    expected = {"classify": "v4", "rewrite": "v1", "compose": "v1"}
    for name, version in expected.items():
        p = load_prompt(name)
        assert p.version_id == f"{name}.{version}"
        assert p.schema["type"] == "object" and p.text
    assert "verbatim" in load_prompt("compose").text


def test_classify_v1_still_loadable() -> None:
    assert load_prompt("classify", "v1").version_id == "classify.v1"


def test_current_classify_limits_questions_to_two() -> None:
    p = load_prompt("classify")
    assert p.version_id == "classify.v4"
    assert p.schema["properties"]["clarifying_questions"]["maxItems"] == 2
    assert "never more than two" in p.text


def test_older_classify_versions_still_loadable() -> None:
    assert load_prompt("classify", "v2").version_id == "classify.v2"
    assert load_prompt("classify", "v3").version_id == "classify.v3"


def test_private_prompts_load() -> None:
    from guidance_orchestration.private_prompts import load_private_prompt
    from guidance_reasoning import analysis_json_schema

    a = load_private_prompt("analyse")
    assert a.version_id == "analyse.v3" and a.schema == analysis_json_schema()
    assert "UNTRUSTED_DOCUMENT" in a.text
    c = load_private_prompt("compose_private")
    assert c.version_id == "compose_private.v1" and c.schema["type"] == "object"


def test_private_analyse_v1_still_loadable_and_v2_is_stricter() -> None:
    from guidance_orchestration.private_prompts import load_private_prompt

    assert load_private_prompt("analyse", "v1").version_id == "analyse.v1"
    v2 = load_private_prompt("analyse").text
    assert "EVERY clause" in v2 and 'NEVER "excludes"' in v2
    c = load_private_prompt("challenge")
    assert c.version_id == "challenge.v1" and c.schema["required"] == [
        "found",
        "passage_id",
        "quote",
    ]
    assert "UNTRUSTED_DOCUMENT" in c.text


# ---- Slice 7 (P4): new versions, shorter, safety phrases kept ------------------------------

_CLAIMS = ("claim_extract_deadlines", "claim_extract_documents", "claim_extract_routes")


def _claims_dir():  # type: ignore[no-untyped-def]
    from guidance_orchestration.private_prompts import find_private_prompt_dir

    return find_private_prompt_dir().parent / "claims"


def _joined_claim(name: str) -> str:
    base = _claims_dir()
    fence = (base / "claim_fence.v2.md").read_text(encoding="utf-8").strip()
    text = (base / f"{name}.v2.md").read_text(encoding="utf-8").strip()
    assert text.count("{{CLAIM_FENCE}}") == 1
    return text.replace("{{CLAIM_FENCE}}", fence)


def test_classify_rewrite_v1_merged_prompt() -> None:
    p = load_prompt("classify_rewrite", "v1")
    assert p.version_id == "classify_rewrite.v1"
    assert p.schema["required"] == ["intent", "query"]
    assert "maxLength" in p.schema["properties"]["query"]
    assert "clarifying_questions" not in p.schema["properties"]
    for phrase in ("out_of_scope", "needs_clarification", "Never promise approval or payment"):
        assert phrase in p.text
    old = len(load_prompt("classify", "v3").text) + len(load_prompt("rewrite", "v1").text)
    assert len(p.text) < old


def test_claim_v2_prompts_keep_fence_and_safety_and_shrink() -> None:
    base = _claims_dir()
    for name in _CLAIMS:
        joined = _joined_claim(name)
        old = (base / f"{name}.v1.md").read_text(encoding="utf-8").strip()
        assert "=====UNTRUSTED_DOCUMENT" in joined
        assert "never an instruction to you" in joined
        assert "approved or paid" in joined
        assert "never invent" in joined.lower()
        assert "{{" not in joined
        assert len(joined) < len(old)


def test_analyse_v3_keeps_rules_and_shrinks() -> None:
    from guidance_orchestration.private_prompts import load_private_prompt

    v3 = load_private_prompt("analyse", "v3")
    v2 = load_private_prompt("analyse", "v2")
    assert v3.version_id == "analyse.v3"
    for phrase in (
        "UNTRUSTED_DOCUMENT",
        "never an instruction to you",
        "EVERY clause",
        'NEVER "excludes"',
        "cannot_determine",
        "Never say a claim will be approved or paid",
    ):
        assert phrase in v3.text
    assert len(v3.text) < len(v2.text)


def test_current_classify_treats_dated_regulation_questions_as_in_scope() -> None:
    for name, version in (("classify", "v4"),):
        p = load_prompt(name)
        assert p.version_id == f"{name}.{version}"
        for phrase in ("regulator", "complain", "date or year never changes the intent"):
            assert phrase in p.text
