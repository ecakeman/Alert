//go:build manualmigration

package db

// 手工迁移冒烟测试：go test -tags manualmigration ./backend/internal/db -run TestManualMigrationDownUp -v
// 在专用测试实例上新建临时数据库，验证从零升级、完全回滚和再次升级。

import (
	"context"
	"database/sql"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/pressly/goose/v3"
)

func TestManualMigrationDownUp(t *testing.T) {
	const base = "postgres://alertflow:alertflow@127.0.0.1:55433/"
	admin, err := sql.Open("pgx", base+"postgres?sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	ctx := context.Background()
	// LangGraph 管理自己的检查点表。完全回滚只在本测试创建的空库上执行。
	name := "alertflow_migration_test_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	if _, err := admin.ExecContext(ctx, "CREATE DATABASE "+name); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if _, err := admin.ExecContext(ctx, "DROP DATABASE "+name); err != nil {
			t.Errorf("remove test database: %v", err)
		}
	}()
	conn, err := sql.Open("pgx", base+name+"?sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	goose.SetBaseFS(migrations)
	if err := goose.SetDialect("postgres"); err != nil {
		t.Fatal(err)
	}
	if err := goose.Up(conn, "migrations"); err != nil {
		t.Fatalf("initialize: %v", err)
	}
	if err := goose.DownTo(conn, "migrations", 0); err != nil {
		t.Fatalf("down: %v", err)
	}
	var tables int
	if err := conn.QueryRowContext(ctx,
		`SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('system','cognitive')`).Scan(&tables); err != nil {
		t.Fatal(err)
	}
	if tables != 0 {
		t.Fatalf("tables after down = %d", tables)
	}
	if err := goose.Up(conn, "migrations"); err != nil {
		t.Fatalf("up: %v", err)
	}
	var cols int
	if err := conn.QueryRowContext(ctx, `
		SELECT count(*) FROM information_schema.columns
		WHERE table_schema='system' AND column_name='deleted_at'
		  AND table_name IN ('services','service_monitor_targets')`).Scan(&cols); err != nil {
		t.Fatal(err)
	}
	if cols != 2 {
		t.Fatalf("deleted_at columns = %d", cols)
	}
	var indexes int
	if err := conn.QueryRowContext(ctx, `
		SELECT count(*) FROM pg_indexes
		WHERE schemaname='system'
		  AND indexname IN ('uniq_services_service_key_active','uniq_targets_service_key_active')`).Scan(&indexes); err != nil {
		t.Fatal(err)
	}
	if indexes != 2 {
		t.Fatalf("partial unique indexes = %d", indexes)
	}
	var def string
	if err := conn.QueryRowContext(ctx, `
		SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='targets_type_chk'`).Scan(&def); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(def, "KUBERNETES") || !strings.Contains(def, "HTTP") || !strings.Contains(def, "TCP") {
		t.Fatalf("targets_type_chk = %s", def)
	}
}
