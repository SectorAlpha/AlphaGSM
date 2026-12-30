"""Published contracts are validated with the established Draft 2020-12 library in CI."""
import json
from pathlib import Path
import pytest
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[3] / 'src/core/control/schemas'


def schema(name):
    value = json.loads((ROOT / (name+'.v1.schema.json')).read_text())
    Draft202012Validator.check_schema(value)
    return Draft202012Validator(value)


@pytest.mark.parametrize('name', ['profile','request','response'])
def test_published_schemas_are_valid(name):
    schema(name)


def test_request_schema_rejects_unexpected_authority_and_runtime_parameters():
    validator = schema('request')
    validator.validate({'protocolVersion':1,'operation':'server.status','params':{'resourceId':'a','grantId':'b'},'clientId':'client','credential':'private'})
    for value in [
        {'operation':'server.exec','params':{}},
        {'operation':'server.start','params':{'resourceId':'a','mounts':['/:/host']}},
        {'operation':'server.status','owner':True},
        {'operation':'capabilities','protocolVersion':True},
        {'operation':'grant.issue','params':{'recipient':'b','resources':['a'],'actions':['exec'],'expiresAt':1}},
    ]:
        with pytest.raises(ValidationError):
            validator.validate(value)


def test_profile_and_response_schemas_match_public_shapes():
    schema('profile').validate({'protocolVersion':1,'socketPath':'/run/clients/control.sock','clientId':'client','credential':'private-profile-placeholder'})
    validator = schema('response')
    for value in [{'ok':True,'result':{'running':False,'containerId':None}},
                  {'ok':False,'error':{'code':'denied','message':'Access denied.'}},
                  {'ok':True,'event':'log','text':'Server ready'}]:
        validator.validate(value)
