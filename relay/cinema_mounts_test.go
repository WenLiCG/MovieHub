package localtree

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/AmbitiousJun/go-emby2openlist/v2/internal/config"
)

func TestStrictCinemaScanBoundaries(t *testing.T) {
	file := filepath.Join(t.TempDir(), "mounts")
	cfg := config.LocalTreeGen{ScanPrefixes: []string{"/aliyun/Movies"}}
	for _, contents := range []string{"", `{"mounts":["/电影库"]}`, `{"mounts":[]}`, `{"mounts":["/other/nested"]}`, `{}`} {
		if contents != "" {
			if err := os.WriteFile(file, []byte(contents), 0600); err != nil {
				t.Fatal(err)
			}
		}
		prefixes, err := cinemaScanPrefixes(file, cfg.ScanPrefixes)
		if contents == `{"mounts":["/other/nested"]}` || contents == `{}` {
			if err == nil {
				t.Fatal("accepted malformed inventory", contents)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		scan := config.LocalTreeGen{ScanPrefixes: prefixes}
		if scan.IsValidPrefix("/aliyun/Movies/file") != (contents == "") || scan.IsValidPrefix("/aliyun/Movies-old") ||
			scan.IsValidPrefix("/电影库/.cinema-upload") || scan.IsValidPrefix("/电影") ||
			scan.IsValidPrefix("/电影库/TV/episode") != (contents == `{"mounts":["/电影库"]}`) {
			t.Fatal("wrong scan scope", prefixes)
		}
	}
}

func TestStrictScanRecoversFromEmptyRoot(t *testing.T) {
	var empty atomic.Bool
	var reads atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var page struct {
			Path string
			Page int
		}
		if err := json.NewDecoder(r.Body).Decode(&page); err != nil {
			t.Error(err)
		}
		reads.Add(1)
		if !empty.Load() && page.Path == "/" && page.Page == 1 {
			fmt.Fprint(w, `{"code":200,"data":{"total":1,"content":[{"name":"aliyun","is_dir":true}]}}`)
			return
		}
		fmt.Fprint(w, `{"code":200,"data":{"total":0,"content":[]}}`)
	}))
	defer server.Close()
	previous := config.C
	defer func() { config.C = previous }()
	config.C = &config.Config{Openlist: &config.Openlist{
		Host: server.URL, Token: "test",
		LocalTreeGen: &config.LocalTreeGen{Threads: 2, ScanPrefixes: []string{"/aliyun/Movies"}},
	}}
	base := t.TempDir()
	s := NewSynchronizer(base, 30)
	for _, blank := range []bool{false, true, true, false} {
		empty.Store(blank)
		before := reads.Load()
		done := make(chan error, 1)
		go func() {
			total, _, removed, err := s.Sync("/", false)
			if err == nil && (removed != 0 || (total == 0) != blank) {
				err = fmt.Errorf("empty=%v total=%d removed=%d", blank, total, removed)
			}
			done <- err
		}()
		select {
		case err := <-done:
			if err != nil || reads.Load() <= before {
				t.Fatalf("did not rescan: %v", err)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("synchronizer blocked")
		}
		if _, err := os.Stat(filepath.Join(base, "aliyun")); err != nil {
			t.Fatal("lost local index", err)
		}
	}
	// A directory creation failure must release outstanding work and allow a retry.
	blocked := filepath.Join(base, "aliyun")
	if err := os.Remove(blocked); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(blocked, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := s.Sync("/", false); err == nil {
		t.Fatal("ignored the write error")
	}
	if err := os.Remove(blocked); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := s.Sync("/", false); err != nil {
		t.Fatal("could not recover after an error", err)
	}
}
