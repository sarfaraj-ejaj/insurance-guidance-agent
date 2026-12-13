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
