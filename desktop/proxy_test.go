package main

import (
	"bufio"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"testing/fstest"
	"time"
)

func testWebFS() fstest.MapFS {
	return fstest.MapFS{
		"index.html":    &fstest.MapFile{Data: []byte("<html>AQuest</html>")},
		"assets/app.js": &fstest.MapFile{Data: []byte("console.log('ok')")},
	}
}

func newTestHandler(t *testing.T, backendURL string) http.Handler {
	t.Helper()
	parsed, err := url.Parse(backendURL)
	if err != nil {
		t.Fatal(err)
	}
	return newWebHandler(testWebFS(), parsed, nil)
}

func TestWebHandlerServesStaticAndSpaFallback(t *testing.T) {
	handler := newTestHandler(t, "http://127.0.0.1:1")

	cases := []struct {
		path        string
		status      int
		bodyContain string
	}{
		{"/", http.StatusOK, "AQuest"},
		{"/aquest", http.StatusOK, "AQuest"},
		{"/strategy-pool/detail", http.StatusOK, "AQuest"},
		{"/assets/app.js", http.StatusOK, "console.log"},
	}
	for _, tc := range cases {
		request := httptest.NewRequest(http.MethodGet, tc.path, nil)
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, request)
		if recorder.Code != tc.status {
			t.Fatalf("%s 状态码为 %d，期望 %d", tc.path, recorder.Code, tc.status)
		}
		if !strings.Contains(recorder.Body.String(), tc.bodyContain) {
			t.Fatalf("%s 响应内容不包含 %q: %s", tc.path, tc.bodyContain, recorder.Body.String())
		}
	}
}

func TestWebHandlerReturns404ForMissingStaticAsset(t *testing.T) {
	handler := newTestHandler(t, "http://127.0.0.1:1")
	request := httptest.NewRequest(http.MethodGet, "/assets/missing.js", nil)
	recorder := httptest.NewRecorder()

	handler.ServeHTTP(recorder, request)

	if recorder.Code != http.StatusNotFound {
		t.Fatalf("缺失的静态资源应返回 404，实际 %d", recorder.Code)
	}
}

func TestWebHandlerRejectsNonGetOnFrontend(t *testing.T) {
	handler := newTestHandler(t, "http://127.0.0.1:1")
	request := httptest.NewRequest(http.MethodPost, "/", nil)
	recorder := httptest.NewRecorder()

	handler.ServeHTTP(recorder, request)

	if recorder.Code != http.StatusMethodNotAllowed {
		t.Fatalf("首页非 GET/HEAD 应返回 405，实际 %d", recorder.Code)
	}
}

func TestWebHandlerProxiesAPIAndHealth(t *testing.T) {
	var seenPaths []string
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenPaths = append(seenPaths, r.Method+" "+r.URL.Path+"?"+r.URL.RawQuery)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true}`)
	}))
	defer backend.Close()

	handler := newTestHandler(t, backend.URL)
	for _, path := range []string{"/api/readyz?x=1", "/healthz", "/readyz"} {
		request := httptest.NewRequest(http.MethodGet, path, nil)
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, request)
		if recorder.Code != http.StatusOK {
			t.Fatalf("%s 代理状态码为 %d", path, recorder.Code)
		}
		if !strings.Contains(recorder.Body.String(), `"ok":true`) {
			t.Fatalf("%s 代理响应不正确: %s", path, recorder.Body.String())
		}
	}
	want := []string{"GET /api/readyz?x=1", "GET /healthz?", "GET /readyz?"}
	if strings.Join(seenPaths, "|") != strings.Join(want, "|") {
		t.Fatalf("后端收到的路径不正确: %v", seenPaths)
	}
}

func TestWebHandlerReturnsBadGatewayWhenBackendUnavailable(t *testing.T) {
	handler := newTestHandler(t, "http://127.0.0.1:1")
	request := httptest.NewRequest(http.MethodGet, "/api/ping", nil)
	recorder := httptest.NewRecorder()

	handler.ServeHTTP(recorder, request)

	if recorder.Code != http.StatusBadGateway {
		t.Fatalf("后端不可用应返回 502，实际 %d", recorder.Code)
	}
	if !strings.Contains(recorder.Body.String(), "后端服务暂不可用") {
		t.Fatalf("错误响应不正确: %s", recorder.Body.String())
	}
}

func TestWebHandlerFlushesSSEWithoutBuffering(t *testing.T) {
	release := make(chan struct{})
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			t.Error("后端响应不支持 Flush")
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: first\n\n")
		flusher.Flush()
		<-release
		_, _ = io.WriteString(w, "data: second\n\n")
		flusher.Flush()
	}))
	defer backend.Close()

	handler := newTestHandler(t, backend.URL)
	frontend := httptest.NewServer(handler)
	defer frontend.Close()

	response, err := http.Get(frontend.URL + "/api/stream")
	if err != nil {
		t.Fatalf("请求流式接口失败: %v", err)
	}
	defer response.Body.Close()

	reader := bufio.NewReader(response.Body)
	firstLine := make(chan string, 1)
	go func() {
		line, _ := reader.ReadString('\n')
		firstLine <- line
	}()

	select {
	case line := <-firstLine:
		if !strings.Contains(line, "data: first") {
			t.Fatalf("首个事件不正确: %q", line)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("SSE 首条事件被代理缓冲，未及时到达客户端")
	}
	close(release)
}

func TestResolveWebFSRejectsDirectoryWithoutIndex(t *testing.T) {
	if _, err := resolveWebFS(t.TempDir()); err == nil {
		t.Fatal("缺少 index.html 的前端目录应当报错")
	}
}
