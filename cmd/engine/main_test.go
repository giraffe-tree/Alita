package main

import (
	"context"
	"errors"
	"github.com/giraffe-tree/Alita/internal/feature"
	"net/http/httptest"
	"strings"
	"testing"
)

type testStore struct {
	values map[string]string
	err    error
}

func (s testStore) Lookup(_ context.Context, e feature.Entity, ids ...string) (map[string]string, error) {
	if e.Source != "1" || e.Kind != "UID" || e.Dimensions[0] != "42" || ids[0] != "F_1234" {
		panic("unexpected lookup")
	}
	return s.values, s.err
}
func TestDecision(t *testing.T) {
	for _, tc := range []struct {
		name   string
		s      testStore
		status int
		body   string
	}{
		{"hit", testStore{map[string]string{"F_1234": "ACTIVITY_RESTRICTED"}, nil}, 200, `{"code":100001,"extra":{"risk_type":"ACTIVITY_RESTRICTED"}}`},
		{"missing", testStore{}, 200, `{"code":100000,"extra":{}}`},
		{"timeout", testStore{err: context.DeadlineExceeded}, 200, `{"code":100000,"extra":{}}`},
		{"error", testStore{err: errors.New("down")}, 503, "feature store unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			r := httptest.NewRequest("POST", "/risk/decide", strings.NewReader(`{"eventCode":"REWARD_APPLY","params":{"user":{"uid":42}}}`))
			r.Header.Set("X-Request-ID", "test")
			handler(tc.s).ServeHTTP(w, r)
			if w.Code != tc.status || strings.TrimSpace(w.Body.String()) != tc.body || w.Header().Get("X-Request-ID") != "test" {
				t.Fatal(w)
			}
		})
	}
}
