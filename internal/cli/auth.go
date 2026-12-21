package cli

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"strconv"
)

type authAction string

const (
	authLogin  authAction = "auth-login"
	authStatus authAction = "auth-status"
	authLogout authAction = "auth-logout"
)

func (o *options) authFlags(fs *flag.FlagSet) {
	add := func(action authAction, help string) {
		fs.BoolFunc(string(action), help, func(value string) error {
			enabled, err := strconv.ParseBool(value)
			if err != nil {
				return err
			}
			if enabled {
				if o.authAction != "" && o.authAction != action {
					return errors.New("--auth-login, --auth-status and --auth-logout are mutually exclusive")
				}
				o.authAction = action
			} else if o.authAction == action {
				o.authAction = ""
			}
			return nil
		})
	}
	add(authLogin, "Log in now, even without a terminal, and exit (otherwise a required browser login exits 3 without a terminal)")
	add(authStatus, "Check the login offline (valid, refreshable or absent)")
	add(authLogout, "Delete the stored login for this client and grant type")
}

func (o options) offlineAuth() bool {
	return o.authAction == authStatus || o.authAction == authLogout
}

var errGrantAbsent = errors.New("no stored login")

type tokenState string

const (
	tokenValid       tokenState = "valid"
	tokenRefreshable tokenState = "refreshable"
	tokenAbsent      tokenState = "absent"
)

func (a *oauthRoundTripper) tokenState() tokenState {
	if a.validAccess() {
		return tokenValid
	}
	if a.machine || (a.tokens.Refresh != "" && a.client.ID != "") {
		return tokenRefreshable
	}
	return tokenAbsent
}

func (o options) runOfflineAuth() error {
	a := oauthRoundTripper{o: o, machine: oauthGrant(o) == "client_credentials"}
	if o.authAction == authStatus {
		if err := a.initialize(); err != nil {
			return err
		}
		state := a.tokenState()
		fmt.Println(state)
		if state == tokenAbsent {
			return errGrantAbsent
		}
		return nil
	}

	unlock, err := a.lockAndReload(context.Background(), false)
	if err != nil {
		return err
	}
	defer unlock()
	if err := a.forgetGrant(); err != nil {
		return err
	}
	fmt.Fprintln(os.Stderr, "logged out:", o.loginTarget())
	return nil
}
