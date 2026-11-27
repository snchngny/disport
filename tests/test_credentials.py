from disport import credentials


def test_rename_reuses_existing_identity_without_rotating_it(monkeypatch):
    values = {("deskport-agent-example-executor", "tls-private-key"): "synthetic-key"}
    monkeypatch.setattr(credentials.keyring, "get_password", lambda service, user: values.get((service, user)))
    monkeypatch.setattr(credentials.keyring, "set_password", lambda service, user, value: values.update({(service, user): value}))
    assert credentials.get_password("disport-agent-example-executor", "tls-private-key") == "synthetic-key"
    assert values[("disport-agent-example-executor", "tls-private-key")] == values[("deskport-agent-example-executor", "tls-private-key")]
