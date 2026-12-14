"""
get_secret() and declared dependencies (the deploy outage of 2026-12-14).

k8sdeploy imported `six` without declaring it; it was installed only through
python-dateutil 2.x. python-dateutil 4 dropped six, so `import k8sdeploy` failed and
every deploy stopped at "Set K8s Variables". The secret encoding must stay exactly
what six.b() produced (latin-1), so existing Kubernetes secrets do not change.
"""
import ast
import base64
import pathlib
import sys
from unittest import mock

import pytest
from botocore.exceptions import ClientError

import k8sdeploy
from k8sdeploy import k8sdeploy as module
from k8sdeploy.k8sdeploy import KubernetesDeploy

PACKAGE_DIR = pathlib.Path(k8sdeploy.__file__).parent
SRC_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "k8sdeploy"

# Import names of the packages declared in pyproject.toml, plus botocore, which
# boto3 always installs. Anything else a module imports must be standard library.
DECLARED = {"boto3", "botocore", "yaml", "jinja2", "k8sdeploy"}


def _top_level_imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def test_tests_run_against_the_source_tree():
    assert PACKAGE_DIR.resolve() == SRC_DIR.resolve(), (
        f"tests imported k8sdeploy from {PACKAGE_DIR}, not {SRC_DIR}; "
        "pyproject's pytest pythonpath should point at src")


@pytest.mark.skipif(sys.version_info < (3, 10), reason="needs sys.stdlib_module_names")
@pytest.mark.parametrize("path", sorted(SRC_DIR.glob("*.py")), ids=lambda p: p.name)
def test_every_import_is_declared_or_standard_library(path):
    undeclared = {
        name for name in _top_level_imports(path)
        if name not in DECLARED and name not in sys.stdlib_module_names
    }
    assert not undeclared, (
        f"{path.name} imports {sorted(undeclared)}, which pyproject.toml does not "
        "declare; a transitive dependency can disappear at any time (six did)")


def _client(**behavior):
    client = mock.Mock()
    client.get_secret_value.configure_mock(**behavior)
    session = mock.Mock()
    session.client.return_value = client
    return session


def _secret(secret_string):
    deploy = KubernetesDeploy.__new__(KubernetesDeploy)
    session = _client(return_value={"SecretString": secret_string})
    with mock.patch.object(module.boto3.session, "Session", return_value=session):
        return deploy.get_secret("some/secret")


@pytest.mark.parametrize("value", [
    "plain-ascii-value",
    '{"user": "svc", "password": "p@ss:w0rd/+="}',
    "café üß",  # latin-1 range: must encode as six.b() did, not as UTF-8
    "",
])
def test_secret_string_is_base64_of_its_latin1_bytes(value):
    assert _secret(value) == base64.b64encode(value.encode("latin-1")).decode("utf-8")


def test_non_latin1_secret_still_raises_like_six_did():
    with pytest.raises(UnicodeEncodeError):
        _secret("snowman ☃")


@pytest.mark.parametrize("code", ["AccessDeniedException", "ResourceNotFoundException",
                                  "ThrottlingException"])
def test_unreadable_secret_fails_with_the_aws_cause(code):
    error = ClientError({"Error": {"Code": code, "Message": "nope"}}, "GetSecretValue")
    deploy = KubernetesDeploy.__new__(KubernetesDeploy)
    with mock.patch.object(module.boto3.session, "Session",
                           return_value=_client(side_effect=error)):
        with pytest.raises(RuntimeError, match=f"dev/app-secret.*{code}"):
            deploy.get_secret("dev/app-secret")
