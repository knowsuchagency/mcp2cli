package cli

func oauthLockBusy(err error) bool { return sharingViolation(err) }
