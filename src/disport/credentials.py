"""Keep identities when an existing independent installation is renamed."""
import keyring


def get_password(service, user):
    value = keyring.get_password(service, user)
    if value is None and service.startswith("disport-"):
        # Compatibility lookup only; do not rotate keys or reset paired devices.
        legacy = "deskport-" + service[len("disport-"):]
        value = keyring.get_password(legacy, user)
        if value is not None:
            keyring.set_password(service, user, value)
    return value
