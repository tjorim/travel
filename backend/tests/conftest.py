import os

import pytest

# Configure development before importing application modules: production startup
# deliberately refuses the public development share-link secret.
os.environ["TRAVEL_ENVIRONMENT"] = "development"

from app.core.authlimit import failed_authentication  # noqa: E402
from app.core.ratelimit import limiter  # noqa: E402


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    """One worker per CPU for the full suite, none for a selection: starting the workers takes longer than a few tests.

    An `-n` on the command line decides for itself.
    """
    arguments = config.invocation_params.args
    if any(str(argument).startswith(("-n", "--numprocesses")) for argument in arguments):
        return None
    options = config.option
    selection = options.keyword or options.markexpr or options.lf or options.collectonly
    full = config.args_source is pytest.Config.ArgsSource.TESTPATHS and not selection
    return None if full else 0


@pytest.fixture(autouse=True)
def _delivery_rate_limit_off():
    # Every test client shares one address, so the visitor limits would otherwise count across unrelated tests.
    # tests/core/test_rate_limit.py switches them on for its own requests.
    limiter.enabled = False
    limiter.reset()
    yield
    limiter.enabled = False
    limiter.reset()


@pytest.fixture(autouse=True)
def _failed_authentication_limit_off():
    # Tests that forge many tokens from one address would otherwise trip the limit; tests/core/test_auth_limit.py enables it.
    failed_authentication.enabled = False
    failed_authentication.reset()
    yield
    failed_authentication.enabled = False
    failed_authentication.reset()


@pytest.fixture(autouse=True)
def _pillow_rejects_truncated_images():
    # WeasyPrint sets ImageFile.LOAD_TRUNCATED_IMAGES on import. The API runs the renderer in a subprocess, so it
    # never reaches the application, but a test that imports app.services.pdf_renderer would leak it into every later test.
    from PIL import ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = False
    yield
    ImageFile.LOAD_TRUNCATED_IMAGES = False
