package feature

import (
	"context"
	"fmt"
	"net/url"
	"strings"

	"github.com/redis/go-redis/v9"
)

type RedisStore struct{ client *redis.Client }

func NewRedisStore(addr string) *RedisStore {
	return &RedisStore{redis.NewClient(&redis.Options{Addr: addr, Protocol: 2, ContextTimeoutEnabled: true, MaxRetries: -1})}
}

func (s *RedisStore) Close() error                   { return s.client.Close() }
func (s *RedisStore) Ping(ctx context.Context) error { return s.client.Ping(ctx).Err() }

func keys(entity Entity, ids []string) []string {
	parts := append([]string{entity.Source, entity.Kind}, entity.Dimensions...)
	for i, p := range parts {
		parts[i] = url.QueryEscape(p)
	}
	prefix := "{" + strings.Join(parts, ":") + "}:"
	out := make([]string, len(ids))
	for i, id := range ids {
		out[i] = prefix + url.QueryEscape(id)
	}
	return out
}

func (s *RedisStore) Lookup(ctx context.Context, entity Entity, ids ...string) (map[string]string, error) {
	out := make(map[string]string, len(ids))
	if len(ids) == 0 {
		return out, nil
	}
	vals, err := s.client.MGet(ctx, keys(entity, ids)...).Result()
	if err != nil {
		return nil, err
	}
	for i, v := range vals {
		if v == nil {
			continue
		}
		text, ok := v.(string)
		if !ok {
			return nil, fmt.Errorf("unexpected feature type %T", v)
		}
		out[ids[i]] = text
	}
	return out, nil
}
