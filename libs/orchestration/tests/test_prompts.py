from guidance_orchestration.prompts import load_prompt


def test_prompts_load_with_schema_and_version() -> None:
    expected = {"classify": "v3", "rewrite": "v1", "compose": "v1"}
    for name, version in expected.items():
        p = load_prompt(name)
        assert p.version_id == f"{name}.{version}"
        assert p.schema["type"] == "object" and p.text
    assert "verbatim" in load_prompt("compose").text


def test_classify_v1_still_loadable() -> None:
    assert load_prompt("classify", "v1").version_id == "classify.v1"


def test_classify_v3_limits_questions_to_two() -> None:
    p = load_prompt("classify")
    assert p.version_id == "classify.v3"
    assert p.schema["properties"]["clarifying_questions"]["maxItems"] == 2
    assert "never more than two" in p.text


def test_older_classify_versions_still_loadable() -> None:
    assert load_prompt("classify", "v2").version_id == "classify.v2"


def test_private_prompts_load() -> None:
    from guidance_orchestration.private_prompts import load_private_prompt
    from guidance_reasoning import analysis_json_schema

    a = load_private_prompt("analyse")
    assert a.version_id == "analyse.v2" and a.schema == analysis_json_schema()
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
