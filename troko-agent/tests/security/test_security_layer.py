from __future__ import annotations
import pytest
from troko_agent.security import (ConfirmationEngine, ConfirmationError, PolicyDocument, PolicyEngine, PolicyRule, RiskLevel, Sensitivity, ToolSecurityMetadata, redact)

def test_policy_defaults_to_deny():
    engine=PolicyEngine(PolicyDocument())
    decision=engine.authorize("pc","read_file",ToolSecurityMetadata())
    assert not decision.allowed and "default deny" in decision.reason

def test_policy_requires_granted_permissions():
    doc=PolicyDocument(rules=[PolicyRule(id="read",server="pc",tool="read_file",allow=True,permissions={"files.read"},max_risk=RiskLevel.LOW,max_sensitivity=Sensitivity.PERSONAL)])
    engine=PolicyEngine(doc); metadata=ToolSecurityMetadata(permissions={"files.read"})
    assert not engine.authorize("pc","read_file",metadata).allowed
    assert engine.authorize("pc","read_file",metadata,granted_permissions={"files.read"}).allowed

def test_policy_rejects_risk_above_rule():
    doc=PolicyDocument(rules=[PolicyRule(id="safe",server="pc",tool="delete",allow=True,max_risk=RiskLevel.MEDIUM)])
    metadata=ToolSecurityMetadata(risk_level=RiskLevel.HIGH,operation_type="delete")
    assert not PolicyEngine(doc).authorize("pc","delete",metadata).allowed

def test_confirmation_is_bound_to_operation_and_arguments_and_single_use():
    now=[100.0]; engine=ConfirmationEngine(ttl_seconds=10,clock=lambda:now[0])
    grant=engine.issue("op-1",{"path":"/tmp/a"})
    with pytest.raises(ConfirmationError): engine.consume(grant.confirmation_id,"op-1",{"path":"/tmp/b"})
    consumed=engine.consume(grant.confirmation_id,"op-1",{"path":"/tmp/a"})
    assert consumed.consumed
    with pytest.raises(ConfirmationError): engine.consume(grant.confirmation_id,"op-1",{"path":"/tmp/a"})

def test_confirmation_expires():
    now=[1.0]; engine=ConfirmationEngine(ttl_seconds=1,clock=lambda:now[0]); grant=engine.issue("op",{})
    now[0]=3
    with pytest.raises(ConfirmationError,match="expired"): engine.consume(grant.confirmation_id,"op",{})

def test_redaction_hides_secrets_recursively():
    value=redact({"api_key":"secret","nested":{"Authorization":"Bearer abc123"},"message":"refresh_token=xyz"})
    assert value["api_key"]=="[REDACTED]"
    assert value["nested"]["Authorization"]=="[REDACTED]"
    assert "xyz" not in value["message"]

def test_versioned_security_files_load_and_default_deny():
    from pathlib import Path
    from troko_agent.security import SecurityConfig
    root=Path(__file__).resolve().parents[2]
    config=SecurityConfig.load(root/"security.json")
    policy=PolicyDocument.load(root/"policies.json")
    assert config.for_tool("pc","move_file").requires_confirmation
    assert policy.default=="deny"

def test_external_integrations_require_explicit_local_permission_grants():
    from pathlib import Path
    from troko_agent.security import SecurityConfig
    root=Path(__file__).resolve().parents[2]
    config=SecurityConfig.load(root/"security.json")
    policy=PolicyDocument.load(root/"policies.json")
    metadata=config.for_tool("integrations","whatsapp_send_text")
    assert metadata is not None and metadata.requires_confirmation
    assert not PolicyEngine(policy).authorize("integrations","whatsapp_send_text",metadata,granted_permissions=config.granted_permissions).allowed
    assert PolicyEngine(policy).authorize("integrations","whatsapp_send_text",metadata,granted_permissions={"whatsapp.send"}).allowed

def test_sensitivity_redaction_hides_personal_and_confidential_arguments():
    from troko_agent.security import redact_arguments
    personal=redact_arguments({"path":"/home/user/private.txt","depth":2},Sensitivity.PERSONAL)
    assert personal=={"path":"[REDACTED]","depth":2}
    confidential=redact_arguments({"to":"18095551234","text":"private message"},Sensitivity.CONFIDENTIAL)
    assert confidential=={"_redacted":True,"argument_keys":["text","to"]}

def test_local_permission_grants_are_loaded_from_ignored_override(tmp_path):
    import json
    from pathlib import Path
    from troko_agent.security import SecurityConfig
    root=Path(__file__).resolve().parents[2]
    local=tmp_path/"security.local.json"
    local.write_text(json.dumps({"version":1,"granted_permissions":["calendar.read"]}),encoding="utf-8")
    config=SecurityConfig.load(root/"security.json",local_path=local)
    assert config.granted_permissions=={"calendar.read"}
