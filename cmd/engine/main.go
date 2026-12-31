// Command engine runs a local demonstration of one decision path.
package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"log"
	"net/http"
	"time"

	"github.com/giraffe-tree/Alita/internal/feature"
)

type request struct {
	Event  string `json:"eventCode"`
	Params struct {
		User struct {
			UID any `json:"uid"`
		} `json:"user"`
	} `json:"params"`
}

func handler(store feature.Store) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /risk/decide", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 200*time.Millisecond)
		defer cancel()
		id := r.Header.Get("X-Request-ID")
		if id == "" {
			id = rand.Text()
		}
		w.Header().Set("X-Request-ID", id)
		var req request
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
		dec.UseNumber()
		if dec.Decode(&req) != nil || dec.Decode(new(any)) != io.EOF {
			http.Error(w, "invalid JSON", 400)
			return
		}
		if req.Event != "REWARD_APPLY" {
			http.Error(w, "unknown demo event", 404)
			return
		}
		var uid string
		switch x := req.Params.User.UID.(type) {
		case string:
			uid = x
		case json.Number:
			uid = x.String()
		}
		code := 100000
		extra := map[string]string{}
		if uid != "" {
			vals, err := store.Lookup(ctx, feature.Entity{Source: "1", Kind: "UID", Dimensions: []string{uid}}, "F_1234")
			switch {
			case ctx.Err() != nil || errors.Is(err, context.DeadlineExceeded):
			// Event timeout uses the configured default.
			case err != nil:
				http.Error(w, "feature store unavailable", http.StatusServiceUnavailable)
				return
			case vals["F_1234"] == "ACTIVITY_RESTRICTED":
				code = 100001
				extra["risk_type"] = vals["F_1234"]
			}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"code": code, "extra": extra})
	})
	return mux
}

func main() {
	addr := flag.String("kv", "127.0.0.1:6666", "Redis protocol endpoint")
	listen := flag.String("listen", "127.0.0.1:8080", "HTTP address")
	flag.Parse()
	store := feature.NewRedisStore(*addr)
	defer store.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := store.Ping(ctx); err != nil {
		log.Fatal(err)
	}
	s := http.Server{Addr: *listen, Handler: handler(store), ReadTimeout: 3 * time.Second, WriteTimeout: 4 * time.Second}
	log.Printf("Alita demo listening on %s", *listen)
	log.Fatal(s.ListenAndServe())
}
