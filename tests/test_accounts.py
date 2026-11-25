from job_pipeline.accounts import AccountError, Accounts


def test_create_and_authenticate_a_local_account(tmp_path):
    store = Accounts(tmp_path / "accounts.json")
    created = store.create(" Ada@Example.com ", "a secure password")

    assert created["email"] == "ada@example.com"
    assert store.authenticate("ada@example.com", "a secure password") == created
    assert "a secure password" not in (tmp_path / "accounts.json").read_text(encoding="utf-8")


def test_account_rejects_duplicate_or_bad_sign_in(tmp_path):
    store = Accounts(tmp_path / "accounts.json")
    store.create("ada@example.com", "a secure password")

    try:
        store.create("ada@example.com", "another secure password")
    except AccountError as error:
        assert "already exists" in str(error)
    else:
        raise AssertionError("duplicate account was accepted")
    try:
        store.authenticate("ada@example.com", "wrong password")
    except AccountError as error:
        assert "incorrect" in str(error)
    else:
        raise AssertionError("wrong password was accepted")
