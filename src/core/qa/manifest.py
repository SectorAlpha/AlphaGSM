"""Strict versioned run requests, validated with the maintained JSON Schema library."""
import json
from pathlib import Path
from jsonschema import Draft202012Validator, ValidationError


def validate_manifest(value):
    schema = json.loads((Path(__file__).parent / 'schemas/manifest.v1.schema.json').read_text(encoding='utf-8'))
    try:
        Draft202012Validator(schema).validate(value)
    except ValidationError as error:
        raise ValueError('invalid-manifest') from error
    return value


def load_manifest(path):
    with open(path, 'rb') as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError('manifest-too-large')
    try:
        return validate_manifest(json.loads(data))
    except (ValueError, UnicodeError) as error:
        raise ValueError('invalid-manifest') from error
