package feature

import "testing"

func TestKeys(t *testing.T) {
	got := keys(Entity{"1", "UID", []string{"42"}}, []string{"F_1234", "F_1235"})
	if got[0] != "{1:UID:42}:F_1234" || got[1] != "{1:UID:42}:F_1235" {
		t.Fatal(got)
	}
	got = keys(Entity{"1", "PAIR", []string{"a:b", "c}"}}, []string{"F_1"})
	if got[0] != "{1:PAIR:a%3Ab:c%7D}:F_1" {
		t.Fatal(got)
	}
}
