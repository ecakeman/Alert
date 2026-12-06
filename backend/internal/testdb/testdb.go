// Package testdb owns fixtures on the dedicated MySQL integration-test instance.
package testdb

import (
	"context"
	"database/sql"
	"os"
	"testing"

	"github.com/ecakeman/alertflow/backend/internal/db"
)

func dsn() string {
	if value := os.Getenv("ALERTFLOW_TEST_DATABASE_URL"); value != "" {
		return value
	}
	return "alertflow:alertflow@tcp(127.0.0.1:55433)/alertflow_system?parseTime=true"
}

// Run holds a named lock on the same connection across the package's tests so
// the api and system packages cannot clear each other's fixtures.
func Run(m *testing.M) int {
	pool, err := db.Open(dsn())
	if err != nil {
		panic(err)
	}
	defer pool.Close()
	ctx := context.Background()
	conn, err := pool.Conn(ctx)
	if err != nil {
		panic(err)
	}
	defer conn.Close()
	var locked int
	if err := conn.QueryRowContext(ctx, "SELECT GET_LOCK('alertflow.go-tests',120)").Scan(&locked); err != nil {
		panic(err)
	}
	if locked != 1 {
		panic("timed out acquiring MySQL test lock")
	}
	defer conn.ExecContext(ctx, "SELECT RELEASE_LOCK('alertflow.go-tests')")
	return m.Run()
}

func Open(t *testing.T) *sql.DB {
	t.Helper()
	conn, err := db.Open(dsn())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	tx, err := conn.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	for _, table := range []string{
		"alertflow_cognitive.fault_index_jobs", "alertflow_cognitive.fault_document_revisions", "alertflow_cognitive.fault_documents",
		"alertflow_cognitive.episode_artifacts", "alertflow_cognitive.agent_task_receipts",
		"alertflow_system.episode_fault_document_refs", "alertflow_system.episode_input_versions", "alertflow_system.episode_artifact_refs",
		"alertflow_system.outbox_events", "alertflow_system.agent_tasks", "alertflow_system.episode_app_events",
		"alertflow_system.application_event_receipts", "alertflow_system.episodes", "alertflow_system.service_monitor_points",
		"alertflow_system.service_source_states", "alertflow_system.service_monitor_target_states", "alertflow_system.service_monitor_targets", "alertflow_system.services",
	} {
		if _, err = tx.Exec("DELETE FROM " + table); err != nil {
			t.Fatal(err)
		}
	}
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	return conn
}
