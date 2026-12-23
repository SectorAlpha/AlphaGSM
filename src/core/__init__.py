"""Core command-dispatch and process-management helpers for AlphaGSM."""

import sys

# The update worker needs no profile. The desktop protocol selects its explicit
# first-start config before importing the server module that reads those paths.
if sys.argv[1:2] not in (["--_complete-self-update"], ["--_verify-release-proof"], ["desktop"], ["qa"]):
    from .main import *
