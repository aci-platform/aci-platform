from approval_links import derive_secret, make_token, verify_token

SECRET = "s3cret"
NOW = 1_800_000_000


def test_valid_token():
    t = make_token("con_1", NOW + 600, SECRET)
    assert verify_token(t, "con_1", SECRET, NOW)

def test_wrong_contract():
    t = make_token("con_1", NOW + 600, SECRET)
    assert not verify_token(t, "con_2", SECRET, NOW)

def test_expired():
    t = make_token("con_1", NOW + 600, SECRET)
    assert not verify_token(t, "con_1", SECRET, NOW + 600)
    assert not verify_token(t, "con_1", SECRET, NOW + 601)

def test_wrong_secret():
    t = make_token("con_1", NOW + 600, SECRET)
    assert not verify_token(t, "con_1", "other", NOW)

def test_extending_the_expiry_breaks_the_signature():
    exp, sig = make_token("con_1", NOW + 600, SECRET).split(".")
    assert not verify_token(f"{NOW + 99999}.{sig}", "con_1", SECRET, NOW)

def test_garbage_and_empty():
    for bad in (None, "", "abc", "123.456", "x.y", "1." + "g" * 64, "../../etc/passwd"):
        assert not verify_token(bad, "con_1", SECRET, NOW)
    assert not verify_token(make_token("con_1", NOW + 600, ""), "con_1", "", NOW)

def test_derived_secret_is_stable_and_not_the_admin_token():
    assert derive_secret("tok") == derive_secret(" tok ")
    assert derive_secret("tok") != "tok" and len(derive_secret("tok")) == 64
