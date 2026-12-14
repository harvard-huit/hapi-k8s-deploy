"""
get_secret() without six (the deploy outage of 2026-12-14).

k8sdeploy imported `six` without declaring it; it was installed only through
python-dateutil 2.x. python-dateutil 4 dropped six, so `import k8sdeploy` failed and
every deploy stopped at "Set K8s Variables". The secret encoding must stay exactly
what six.b() produced (latin-1), so existing Kubernetes secrets do not change.
"""
import ast
import base64
import pathlib
from unittest import mock

import pytest

from k8sdeploy import k8sdeploy as module
from k8sdeploy.k8sdeploy import KubernetesDeploy

SOURCE = pathlib.Path(module.__file__)


def test_k8sdeploy_does_not_import_six():
    tree = ast.parse(SOURCE.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "six" not in imported, "six is not a declared dependency; do not import it"


def _secret(secret_string):
    client = mock.Mock()
    client.get_secret_value.return_value = {"SecretString": secret_string}
    session = mock.Mock()
    session.client.return_value = client
    deploy = KubernetesDeploy.__new__(KubernetesDeploy)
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
