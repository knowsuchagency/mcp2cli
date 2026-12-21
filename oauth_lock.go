package main

import (
	"context"
	"fmt"
	"path/filepath"
	"time"
)

func (s oauthStore) tryLock() (func(), error) {
	return lockSession(filepath.Join(string(s), "grant.lock"))
}

// Keep the lock until the entire refresh or login, including any cache
// invalidation, has finished. A peer may have rotated the refresh token
// since initialization, even if we get the lock on our first attempt.
func (a *oauthRoundTripper) lockAndReload(ctx context.Context, interactive bool) (func(), error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	s := a.store
	if s == "" {
		var err error
		s, err = openOAuthStore(a.o)
		if err != nil {
			return nil, err
		}
	}
	unlock, err := s.tryLock()
	if err != nil && oauthLockBusy(err) {
		limit := 30 * time.Second
		if interactive {
			limit = 5 * time.Minute
		}
		wait, cancel := context.WithTimeout(ctx, limit)
		defer cancel()
		retry := time.NewTicker(50 * time.Millisecond)
		defer retry.Stop()
		for err != nil && oauthLockBusy(err) {
			select {
			case <-wait.Done():
				return nil, fmt.Errorf("waiting for OAuth grant lock: %w", wait.Err())
			case <-retry.C:
				unlock, err = s.tryLock()
			}
		}
	}
	if err != nil {
		return nil, fmt.Errorf("locking OAuth grant: %w", err)
	}
	a.store = s
	a.reload(true)
	return unlock, nil
}
