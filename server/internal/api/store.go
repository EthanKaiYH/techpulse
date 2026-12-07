// 只读数据访问层：所有 SQL 都针对 Python 采集端建立的表结构。
package api

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

// SchemaVersion 是健康检查要求的 alembic_version。
const SchemaVersion = "0003"

// QueryTimeout 是单个请求的数据库查询上限。
const QueryTimeout = 3 * time.Second

type Store struct {
	db *sql.DB
}

// Open 以只读模式打开数据库文件。文件尚不存在时不报错，
// 由 /healthz 反映真实可用性（支持服务先起、库后建）。
func Open(dbPath string) (*Store, error) {
	if strings.TrimSpace(dbPath) == "" {
		return nil, fmt.Errorf("TECHPULSE_DB_PATH 未设置")
	}
	if _, err := os.Stat(dbPath); os.IsNotExist(err) {
		// 记录但不阻止启动：healthz 会报 unavailable
		return &Store{db: nil}, nil
	}
	dsn := "file:" + filepath.ToSlash(dbPath) + "?mode=ro"
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(4)
	db.SetMaxIdleConns(4)
	// 探测一次，尽快暴露 DSN 问题
	ctx, cancel := context.WithTimeout(context.Background(), QueryTimeout)
	defer cancel()
	if err := db.PingContext(ctx); err != nil {
		db.Close()
		return nil, fmt.Errorf("只读打开数据库失败: %w", err)
	}
	return &Store{db: db}, nil
}

func (s *Store) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}

// DeadlineContext 返回带查询超时的 context。
func (s *Store) DeadlineContext(parent context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeout(parent, QueryTimeout)
}

// Dataset 读取数据集类型（live / sample），未登记返回空串。
func (s *Store) Dataset(ctx context.Context) (string, error) {
	if s.db == nil {
		return "", sql.ErrConnDone
	}
	var value string
	err := s.db.QueryRowContext(ctx, "SELECT value FROM collector_state WHERE key='dataset'").Scan(&value)
	if err == sql.ErrNoRows {
		return "", nil
	}
	return value, err
}

// SchemaReady 检查迁移是否到位（healthz 口径）。
func (s *Store) SchemaReady(ctx context.Context) (bool, string) {
	if s.db == nil {
		return false, "数据库文件不存在"
	}
	var version string
	err := s.db.QueryRowContext(ctx, "SELECT version_num FROM alembic_version").Scan(&version)
	if err == sql.ErrNoRows {
		return false, "迁移记录缺失"
	}
	if err != nil {
		return false, "数据库不可读: " + err.Error()
	}
	if version != SchemaVersion {
		return false, "迁移版本不符: " + version
	}
	return true, ""
}
