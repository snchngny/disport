class PairingError(Exception):
    pass

class PairingAlreadyInProgress(PairingError):
    pass

class WrongPinError(PairingError):
    pass
