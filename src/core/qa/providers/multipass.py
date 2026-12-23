"""Multipass launch planning, with no implicit host installation or name-only deletion."""
from pathlib import Path
import re


def launch_arguments(name, image, limits):
    if not re.fullmatch(r'qa-[a-z0-9-]{1,48}', name):
        raise ValueError('invalid-provider-name')
    path = Path(image)
    if not path.is_absolute():
        raise ValueError('pinned-image-path-required')
    return ['multipass', 'launch', path.as_uri(), '--name', name,
            '--cpus', str(limits['cpu']), '--memory', str(limits['memoryMiB']) + 'M',
            '--disk', str(limits['diskMiB']) + 'M', '--cloud-init', '-']


def observed_controls(requested, observed):
    result = {}
    for control, field in [('cpu', 'cpu'), ('memory', 'memoryMiB'), ('disk', 'diskMiB')]:
        wanted, actual = requested[field], observed.get(field)
        # Guest usable RAM excludes kernel overhead; allocation must not exceed the ceiling.
        matches = actual == wanted
        if control == 'memory' and isinstance(actual, int):
            matches = wanted * .95 <= actual <= wanted
        result[control] = {'requested': wanted, 'status': 'enforced' if matches else 'unknown'}
        if actual is not None:
            result[control]['observed'] = actual
    return result


def preflight():
    """A name is not an immutable provider ID; safe launch/cleanup needs an outer observer."""
    return {'status': 'unsupported', 'reason': 'immutable-instance-observer-unavailable'}
