from pathlib import Path
import yaml


def _load_openapi() -> dict:
    spec_path = Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.yaml"
    return yaml.safe_load(spec_path.read_text(encoding="utf-8"))


def test_proposal_api_paths_are_defined_in_openapi() -> None:
    spec = _load_openapi()
    paths = spec["paths"]

    assert "/jobs/{id}/proposal" in paths
    assert {"post", "get"} <= set(paths["/jobs/{id}/proposal"])
    assert "requestBody" not in paths["/jobs/{id}/proposal"]["post"]

    assert "/jobs/{id}/proposal/decision" in paths
    decision_post = paths["/jobs/{id}/proposal/decision"]["post"]
    assert decision_post["responses"]["400"] == {
        "$ref": "#/components/responses/ProposalBadRequest"
    }


def test_agent_advice_schema_enforces_closed_actions_evidence_and_confidence() -> None:
    spec = _load_openapi()
    schemas = spec["components"]["schemas"]

    actions = schemas["ProposalAction"]["enum"]
    assert len(actions) == 5
    assert "offer_alternative_space" in actions
    assert "verify_external_schedule" in actions

    advice = schemas["AgentAdvice"]
    assert advice["additionalProperties"] is False
    assert set(advice["required"]) == {"action", "reason", "evidence", "confidence"}
    assert advice["properties"]["reason"]["minLength"] >= 1
    assert advice["properties"]["reason"]["pattern"] == r"\S"
    assert advice["properties"]["evidence"]["minItems"] == 1
    assert advice["properties"]["confidence"]["minimum"] == 0
    assert advice["properties"]["confidence"]["maximum"] == 1

    evidence_item = schemas["EvidenceItem"]
    assert evidence_item["additionalProperties"] is False
    assert set(evidence_item["required"]) == {"field", "value"}

    forbidden_fields = {"user_id", "token", "secret", "password", "authorization", "cookie"}
    assert set(schemas["EvidenceField"]["enum"]).isdisjoint(forbidden_fields)


def test_operator_decision_is_separated_from_agent_output() -> None:
    spec = _load_openapi()
    schemas = spec["components"]["schemas"]

    record = schemas["ProposalRecord"]
    assert record["additionalProperties"] is False
    assert {"agent_output", "operator_decision"} <= set(record["required"])
    assert record["properties"]["agent_output"] == {"$ref": "#/components/schemas/AgentAdvice"}

    decision_req = schemas["OperatorDecisionRequest"]
    assert decision_req["additionalProperties"] is False
    assert set(decision_req["required"]) == {"proposal_id", "decision", "comment"}
    assert decision_req["properties"]["decision"] == {
        "$ref": "#/components/schemas/OperatorDecisionChoice"
    }
    assert schemas["OperatorDecisionChoice"]["enum"] == ["accept", "reject"]
    assert decision_req["properties"]["comment"]["minLength"] >= 1
    assert decision_req["properties"]["comment"]["pattern"] == r"\S"

    decision_saved = schemas["OperatorDecision"]
    assert decision_saved["additionalProperties"] is False
    assert set(decision_saved["required"]) == {"decision", "comment", "decided_by", "decided_at"}
    assert decision_saved["properties"]["comment"]["pattern"] == r"\S"
