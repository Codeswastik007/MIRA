"""Item 5: admin bootstrap from ADMIN_PASSWORD, never from a committed DB."""

import subprocess

import pytest

from conftest import ADMIN_PW, ROOT, sign_in
from core import accounts


@pytest.mark.parametrize("bad", [None, "", "   ", "choose-a-real-password",
                                 "CHANGEME", "password", "admin", "short7!"])
def test_rejects_unset_default_or_short_admin_password(bad):
    with pytest.raises(ValueError):
        accounts.validate_admin_password(bad)


def test_accepts_real_admin_password():
    assert accounts.validate_admin_password(ADMIN_PW) == ADMIN_PW


def test_first_run_seeds_admin_from_env(fresh_dbs):
    assert not accounts.DB_PATH.exists()
    accounts.init(bootstrap_admin={"username": "admin", "password": ADMIN_PW,
                                   "full_name": "Administrator"})
    assert accounts.DB_PATH.exists()
    res = accounts.authenticate("admin", ADMIN_PW)
    assert res["ok"] and res["user"]["role"] == "admin"


def test_existing_admin_is_not_overwritten(fresh_dbs):
    seed = {"username": "admin", "password": ADMIN_PW, "full_name": "A"}
    accounts.init(bootstrap_admin=seed)
    accounts.init(bootstrap_admin={**seed, "password": "another-password-9"})
    assert accounts.authenticate("admin", ADMIN_PW)["ok"]
    assert not accounts.authenticate("admin", "another-password-9")["ok"]


def test_accounts_db_is_not_tracked_and_is_ignored():
    tracked = subprocess.run(["git", "ls-files", "data/accounts.db"],
                             cwd=ROOT, capture_output=True, text=True).stdout
    assert tracked.strip() == ""
    assert subprocess.run(["git", "check-ignore", "-q", "--no-index",
                           "data/accounts.db"], cwd=ROOT).returncode == 0


# --- through the real app ---------------------------------------------------
@pytest.mark.parametrize("value", [None, "choose-a-real-password"])
def test_app_refuses_to_start_without_real_admin_password(app, monkeypatch,
                                                         value):
    if value is None:
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("ADMIN_PASSWORD", value)
    app.run()
    assert any("Refusing to start" in e.value for e in app.error)
    assert not [t for t in app.text_input if t.key == "li_user"]
    assert not accounts.DB_PATH.exists()          # nothing was seeded


def test_app_first_run_admin_can_sign_in(app):
    sign_in(app)
    assert app.session_state["user"]["username"] == "admin"
