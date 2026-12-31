package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestTrayPoolStatus(t *testing.T) {
	cases := []struct {
		name, response, title, phase string
		status                       int
	}{
		{"研究", `{"data":{"items":[{"status":"running","mode":"full","completed_symbols":80,"skipped_symbols":70,"finished_symbols":12,"total_symbols":20,"phase_label":" 风控   寻优 "} ]}}`,
			"策略池研究：12/20", "风控 寻优", 200},
		{"信号", `{"data":{"items":[{"status":"running","mode":"signals","completed_symbols":8,"skipped_symbols":4,"failed_symbols":1,"total_symbols":10}]}}`,
			"刷新策略信号：9/10", "", 200},
		{"排队", `{"data":{"items":[{"status":"queued","mode":"single"}]}}`, "逐股策略重跑：排队中", "", 200},
		{"取消", `{"data":{"items":[{"status":"running","mode":"full","cancel_requested":true}]}}`, "策略池研究：取消中", "", 200},
		{"空闲", `{"data":{"items":[{"status":"completed"}]}}`, "策略池：暂无运行任务", "", 200},
		{"不可用", `{}`, "策略池：状态暂不可用", "", 503},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/strategy-pool/jobs" || r.Method != http.MethodGet {
					t.Errorf("unexpected request %s %s", r.Method, r.URL)
				}
				w.WriteHeader(tc.status)
				_, _ = fmt.Fprint(w, tc.response)
			}))
			defer server.Close()
			title, phase := trayPoolStatus(context.Background(), server.Client(), server.URL)
			if title != tc.title || phase != tc.phase {
				t.Fatalf("got (%q, %q), want (%q, %q)", title, phase, tc.title, tc.phase)
			}
		})
	}
}
