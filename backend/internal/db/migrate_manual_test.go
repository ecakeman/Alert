//go:build manualmigration

package db

import (
	"context"
	"database/sql"
	"io/fs"
	"os"
	"strings"
	"testing"
	"testing/fstest"

	"github.com/go-sql-driver/mysql"
	"github.com/google/uuid"
	"github.com/pressly/goose/v3"
)

// TestManualMigrationDownUp runs the embedded migrations in two newly created
// databases. The admin account must have CREATE DATABASE and DROP DATABASE.
func TestManualMigrationDownUp(t *testing.T) {
	dsn := os.Getenv("ALERTFLOW_TEST_MYSQL_ADMIN_DSN")
	if dsn == "" {
		t.Fatal("set ALERTFLOW_TEST_MYSQL_ADMIN_DSN to a MySQL test instance")
	}
	cfg, err := mysql.ParseDSN(dsn)
	if err != nil {
		t.Fatal(err)
	}
	admin, err := sql.Open("mysql", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	ctx := context.Background()
	prefix := "af_test_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	system, cognitive := prefix+"_system", prefix+"_cognitive"
	for _, schema := range []string{system, cognitive} {
		if _, err := admin.ExecContext(ctx, "CREATE DATABASE "+schema+" CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"); err != nil {
			t.Fatal(err)
		}
		defer func() {
			if _, err := admin.ExecContext(ctx, "DROP DATABASE "+schema); err != nil {
				t.Errorf("remove schema %s: %v", schema, err)
			}
		}()
	}
	cfg.DBName, cfg.ParseTime = system, true
	conn, err := sql.Open("mysql", cfg.FormatDSN())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	files := fstest.MapFS{}
	paths, err := fs.Glob(migrations, "migrations/*.sql")
	if err != nil {
		t.Fatal(err)
	}
	qualifiers := strings.NewReplacer("alertflow_system.", system+".", "alertflow_cognitive.", cognitive+".")
	for _, path := range paths {
		data, err := migrations.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		files[strings.TrimPrefix(path, "migrations/")] = &fstest.MapFile{Data: []byte(qualifiers.Replace(string(data)))}
	}
	p, err := goose.NewProvider(goose.DialectMySQL, conn, files, goose.WithSessionLocker(migrationLock{}))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.Up(ctx); err != nil {
		t.Fatalf("initialize: %v", err)
	}
	if _, err := p.DownTo(ctx, 0); err != nil {
		t.Fatalf("down: %v", err)
	}
	var count int
	if err := conn.QueryRowContext(ctx, `SELECT COUNT(*) FROM information_schema.tables
		WHERE table_schema IN (?, ?) AND table_name <> 'goose_db_version'`, system, cognitive).Scan(&count); err != nil || count != 0 {
		t.Fatalf("tables after down = %d, err = %v", count, err)
	}
	if _, err := p.Up(ctx); err != nil {
		t.Fatalf("up: %v", err)
	}
	if err := conn.QueryRowContext(ctx, `SELECT COUNT(DISTINCT index_name) FROM information_schema.statistics
		WHERE table_schema=? AND non_unique=0 AND index_name IN
		('uniq_services_service_key_active','uniq_targets_service_key_active','uniq_active_episode_per_service','uniq_active_agent_task_per_episode')`, system).Scan(&count); err != nil || count != 4 {
		t.Fatalf("active unique indexes = %d, err = %v", count, err)
	}
	if err := conn.QueryRowContext(ctx, `SELECT COUNT(*) FROM information_schema.key_column_usage
		WHERE (table_schema=? AND table_name='episode_fault_document_refs' AND referenced_table_name IN ('episodes','agent_tasks'))
		   OR (table_schema=? AND table_name='fault_index_jobs' AND referenced_table_name='fault_document_revisions')`, system, cognitive).Scan(&count); err != nil || count != 3 {
		t.Fatalf("archive foreign keys = %d, err = %v", count, err)
	}
	var def string
	if err := conn.QueryRowContext(ctx, `SELECT check_clause FROM information_schema.check_constraints
		WHERE constraint_schema=? AND constraint_name='targets_type_chk'`, system).Scan(&def); err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"HTTP", "TCP", "KUBERNETES"} {
		if !strings.Contains(def, kind) {
			t.Errorf("target type %s missing from %s", kind, def)
		}
	}
}
