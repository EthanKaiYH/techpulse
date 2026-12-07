// TechPulse 只读 API 入口。
//
// 以 mode=ro 打开与 Python 采集端共享的 SQLite 文件，
// 监听地址默认 127.0.0.1:8091，可用 TECHPULSE_LISTEN_ADDR 覆盖。
package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"techpulse/server/internal/api"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)

	dbPath := os.Getenv("TECHPULSE_DB_PATH")
	addr := os.Getenv("TECHPULSE_LISTEN_ADDR")
	if addr == "" {
		addr = "127.0.0.1:8091"
	}

	server, err := api.New(dbPath)
	if err != nil {
		log.Fatalf("techpulse-api: %v", err)
	}

	httpServer := &http.Server{
		Addr:              addr,
		Handler:           server.Routes(),
		ReadHeaderTimeout: 5 * time.Second,
	}

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, os.Interrupt, syscall.SIGTERM)
	go func() {
		<-stop
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(ctx)
	}()

	log.Printf("techpulse-api listening on %s (db=%s, mode=ro)", addr, dbPath)
	if err := httpServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatalf("techpulse-api: %v", err)
	}
}
