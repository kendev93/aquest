package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

type trayPoolJob struct {
	CancelRequested bool   `json:"cancel_requested"`
	Status          string `json:"status"`
	Mode            string `json:"mode"`
	Phase           string `json:"phase_label"`
	Finished        *int   `json:"finished_symbols"`
	Done            int    `json:"completed_symbols"`
	Skipped         int    `json:"skipped_symbols"`
	Failed          int    `json:"failed_symbols"`
	Total           int    `json:"total_symbols"`
}

func trayPoolStatus(ctx context.Context, client *http.Client, apiURL string) (string, string) {
	const unavailable = "策略池：状态暂不可用"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, apiURL+"/api/v1/strategy-pool/jobs?limit=2", nil)
	if err != nil {
		return unavailable, ""
	}
	response, err := client.Do(req)
	if err != nil {
		return unavailable, ""
	}
	defer response.Body.Close()
	var body struct {
		Data struct {
			Items []trayPoolJob `json:"items"`
		} `json:"data"`
	}
	if response.StatusCode != http.StatusOK ||
		json.NewDecoder(io.LimitReader(response.Body, 64<<10)).Decode(&body) != nil ||
		body.Data.Items == nil {
		return unavailable, ""
	}
	for _, job := range body.Data.Items {
		if job.Status != "queued" && job.Status != "running" && job.Status != "cancelling" {
			continue
		}
		label := "策略池研究"
		switch job.Mode {
		case "signals":
			label = "刷新策略信号"
		case "single":
			label = "逐股策略重跑"
		case "portfolio":
			label = "策略组合回测"
		}
		if job.CancelRequested || job.Status == "cancelling" {
			return label + "：取消中", ""
		}
		if job.Status == "queued" {
			return label + "：排队中", ""
		}
		title := label + "：运行中"
		if job.Total > 0 {
			done := job.Done + job.Failed
			if job.Mode == "full" {
				done -= job.Skipped
			}
			if job.Finished != nil {
				done = *job.Finished
			}
			title = fmt.Sprintf("%s：%d/%d", label, min(max(done, 0), job.Total), job.Total)
		}
		phase := []rune(strings.Join(strings.Fields(job.Phase), " "))
		if len(phase) > 48 {
			return title, string(phase[:48]) + "…"
		}
		return title, string(phase)
	}
	return "策略池：暂无运行任务", ""
}

func pollTrayPoolStatus(ctx context.Context, apiURL string, update func(string, string)) {
	client := &http.Client{Timeout: 2 * time.Second}
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for ctx.Err() == nil {
		title, phase := trayPoolStatus(ctx, client, apiURL)
		if ctx.Err() != nil {
			return
		}
		update(title, phase)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
