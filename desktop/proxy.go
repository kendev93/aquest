package main

import (
	"context"
	"embed"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// 发布构建时由构建脚本把 web-ui/dist 复制到 desktop/webdist/dist 后嵌入二进制；
// 开发模式可用 --web-dir 指向仓库内的构建产物。
//
//go:embed all:webdist/dist
var embeddedWeb embed.FS

// resolveWebFS 返回前端静态资源文件系统。
func resolveWebFS(webDir string) (fs.FS, error) {
	if trimmed := strings.TrimSpace(webDir); trimmed != "" {
		indexPath := filepath.Join(trimmed, "index.html")
		info, err := os.Stat(indexPath)
		if err != nil || info.IsDir() {
			return nil, fmt.Errorf("前端目录缺少 index.html: %s", trimmed)
		}
		return os.DirFS(trimmed), nil
	}
	sub, err := fs.Sub(embeddedWeb, "webdist/dist")
	if err != nil {
		return nil, fmt.Errorf("读取内嵌前端资源失败: %w", err)
	}
	if _, err := fs.Stat(sub, "index.html"); err != nil {
		return nil, errors.New("内嵌前端资源不完整，请先构建前端并重新打包")
	}
	return sub, nil
}

// newWebHandler 构造本地前端服务：静态资源 + SPA 回退 + API 反向代理。
func newWebHandler(webFS fs.FS, backendURL *url.URL, logger *log.Logger) http.Handler {
	proxy := httputil.NewSingleHostReverseProxy(backendURL)
	// SSE 进度流必须逐块转发，不能等缓冲区满；等价于 nginx 的
	// proxy_buffering off / X-Accel-Buffering: no。
	proxy.FlushInterval = -1
	proxy.Transport = &http.Transport{
		Proxy: http.ProxyFromEnvironment,
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		// 波段研究、条件研究等同步请求可能运行数分钟，读超时与现有 nginx 保持一致。
		ResponseHeaderTimeout: 900 * time.Second,
		IdleConnTimeout:       90 * time.Second,
		ForceAttemptHTTP2:     false,
	}
	proxy.ErrorHandler = func(w http.ResponseWriter, r *http.Request, err error) {
		if logger != nil {
			logger.Printf("反向代理失败 %s %s: %v", r.Method, r.URL.Path, err)
		}
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write([]byte(`{"detail":"后端服务暂不可用"}`))
	}

	fileServer := http.FileServer(http.FS(webFS))
	indexHTML, indexErr := fs.ReadFile(webFS, "index.html")

	mux := http.NewServeMux()
	mux.Handle("/api/", proxy)
	mux.Handle("/healthz", proxy)
	mux.Handle("/readyz", proxy)
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		clean := strings.TrimPrefix(path.Clean("/"+r.URL.Path), "/")
		if clean == "" {
			clean = "index.html"
		}
		if info, err := fs.Stat(webFS, clean); err == nil && !info.IsDir() {
			fileServer.ServeHTTP(w, r)
			return
		}
		// 带扩展名的路径按缺失的静态资源处理，避免把 js/css 请求误返回 index.html。
		if path.Ext(clean) != "" {
			http.NotFound(w, r)
			return
		}
		if indexErr != nil {
			http.Error(w, "前端资源缺失", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-cache")
		if r.Method == http.MethodHead {
			return
		}
		_, _ = w.Write(indexHTML)
	})
	return mux
}

// webServer 封装本地 HTTP 服务与监听器。
type webServer struct {
	server   *http.Server
	listener net.Listener
}

// startWebServer 在 127.0.0.1 上启动前端与反代服务。
func startWebServer(
	host string,
	port int,
	handler http.Handler,
	logger *log.Logger,
) (*webServer, error) {
	address := net.JoinHostPort(host, strconv.Itoa(port))
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, fmt.Errorf("监听前端地址 %s 失败: %w", address, err)
	}
	server := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		// 不设置 WriteTimeout：长耗时研究请求与 SSE 不能被固定写超时打断。
		ErrorLog: logger,
	}
	wrapped := &webServer{server: server, listener: listener}
	go func() {
		if serveErr := server.Serve(listener); serveErr != nil &&
			!errors.Is(serveErr, http.ErrServerClosed) &&
			logger != nil {
			logger.Printf("前端服务异常退出: %v", serveErr)
		}
	}()
	return wrapped, nil
}

// shutdown 优雅关闭本地 HTTP 服务。
func (s *webServer) shutdown() {
	if s == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = s.server.Shutdown(ctx)
}
