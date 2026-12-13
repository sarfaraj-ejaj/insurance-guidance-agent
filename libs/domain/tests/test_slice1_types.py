from guidance_domain import Behaviour, Intent, Passage, SourceType


def test_passage_round_trip_and_defaults() -> None:
    p = Passage(
        id="s1.a.0", source_id="s1", title="T", text="clause", source_type=SourceType.public_info
    )
    assert p.language == "en" and p.score is None
    assert Passage.model_validate_json(p.model_dump_json()) == p


def test_enum_values_match_eval_dataset_names() -> None:
    assert {b.value for b in Behaviour} == {
        "answer",
        "abstain",
        "refuse",
        "ask_clarification",
        "redirect_to_signin",
    }
    assert "approval_guarantee" in {i.value for i in Intent}
