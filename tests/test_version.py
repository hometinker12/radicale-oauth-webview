"""VERSION.md repeats the package version, so the two must agree."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_version_md_matches_package_version():
    # Read __init__.py from this tree, not the importable package, which may be
    # an editable install of another checkout.
    init = (ROOT / "src" / "radicale_oauth_webview" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"$', init, re.MULTILINE)
    assert match, "__version__ not found in __init__.py"
    text = (ROOT / "VERSION.md").read_text(encoding="utf-8")
    assert text.strip() == match.group(1)
