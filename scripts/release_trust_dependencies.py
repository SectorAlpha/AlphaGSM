"""Resolve the installed verifier dependency closure for freezing and notices."""
import importlib.metadata


def distributions():
    """Include all active transitive requirements; never silently omit a wheel."""
    from packaging.requirements import Requirement
    pending, result = ['sigstore'], {}
    while pending:
        name = pending.pop()
        distribution = importlib.metadata.distribution(name)
        canonical = distribution.metadata['Name'].lower().replace('_', '-')
        if canonical in result:
            continue
        result[canonical] = distribution
        for text in distribution.requires or ():
            requirement = Requirement(text)
            if requirement.marker is None or requirement.marker.evaluate({'extra': ''}):
                pending.append(requirement.name)
    return result
