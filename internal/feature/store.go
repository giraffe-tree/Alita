// Package feature defines the read contract used by the decision engine.
package feature

import "context"

type Entity struct {
	Source, Kind string
	Dimensions   []string // In the configured order.
}

type Store interface {
	// Lookup omits missing and expired IDs. Empty strings are present values.
	// Backend failures return an error rather than a partial result.
	Lookup(ctx context.Context, entity Entity, ids ...string) (map[string]string, error)
}
