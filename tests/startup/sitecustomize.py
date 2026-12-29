"""Python runs this file by itself when it starts, if this folder is in PYTHONPATH.

That way, commands of the app that tests start as real programs also talk to the stand-in GitHub.
"""

from tests.github_redirect import install

install()
