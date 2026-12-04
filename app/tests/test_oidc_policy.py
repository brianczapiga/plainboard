import pytest

from plainboard.config import Config
from plainboard.services.oidc_policy import evaluate


@pytest.mark.parametrize(
    ("groups", "subject", "bypass", "expected"),
    [
        (["/users"], "regular", False, (True, False)),
        (["/admins"], "regular", False, (False, False)),
        (["/admins"], "regular", True, (True, True)),
        ([], "named-admin", True, (False, False)),
        (["/users"], "named-admin", False, (True, True)),
        (["/users", "/admins"], "regular", False, (True, True)),
        ("/admins", "regular", True, (False, False)),
    ],
)
def test_oidc_admission(groups, subject, bypass, expected):
    config = Config(
        oidc_login_groups=["/users"],
        oidc_admin_groups=["/admins"],
        oidc_admin_subjects=["named-admin"],
        oidc_admin_group_satisfies_login_requirement=bypass,
    )
    result = evaluate(config, subject, {"groups": groups})
    assert (result.admitted, result.admin) == expected
