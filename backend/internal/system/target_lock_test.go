package system

import (
	"context"
	"database/sql"
	"errors"
	"testing"
	"time"

	"github.com/go-sql-driver/mysql"
)

const (
	probeService  = `SELECT 1 FROM alertflow_system.services WHERE service_id=? FOR UPDATE NOWAIT`
	probeTarget   = `SELECT 1 FROM alertflow_system.service_monitor_targets WHERE target_id=? FOR UPDATE NOWAIT`
	probeState    = `SELECT 1 FROM alertflow_system.service_monitor_target_states WHERE target_id=? FOR UPDATE NOWAIT`
	probeManifest = `SELECT 1 FROM alertflow_system.manifest_lock WHERE id=? FOR UPDATE NOWAIT`
)

// Each live transaction pins a separate MySQL session. A NOWAIT probe checks
// the actual InnoDB record lock and succeeds immediately once its owner exits.
func lockTestTx(t *testing.T, ctx context.Context, db *sql.DB) *sql.Tx {
	t.Helper()
	tx, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelReadCommitted})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = tx.Rollback() })
	return tx
}

func assertRowLock(t *testing.T, ctx context.Context, probe *sql.Tx, query string, id any, blocked bool) {
	t.Helper()
	var one int
	err := probe.QueryRowContext(ctx, query, id).Scan(&one)
	if blocked {
		var mysqlErr *mysql.MySQLError
		if !errors.As(err, &mysqlErr) || mysqlErr.Number != 3572 { // ER_LOCK_NOWAIT
			t.Fatalf("expected lock conflict for %s (%v), got %v", query, id, err)
		}
	} else if err != nil || one != 1 {
		t.Fatalf("expected available row for %s (%v), got %v", query, id, err)
	}
}

func TestLockTargetOwnerBeforeTarget(t *testing.T) {
	s := testStore(t)
	owner, target := newSvc(t, s, 1, 1)
	other, otherTarget := newSvc(t, s, 1, 1)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	first := lockTestTx(t, ctx, s.DB)
	writer := lockTestTx(t, ctx, s.DB)
	assertRowLock(t, ctx, first, probeTarget, target, false)
	// A worker holding the child cannot block the first (owner-only) phase.
	if got, err := lockTargetOwner(ctx, writer, target); err != nil || got != owner {
		t.Fatalf("lock owner: %v %v", got, err)
	}
	assertRowLock(t, ctx, first, probeService, owner, true)
	assertRowLock(t, ctx, first, probeService, other, false)
	if err := first.Rollback(); err != nil {
		t.Fatal(err)
	}
	if got, sid, err := lockTarget(ctx, writer, target); err != nil || got.TargetID != target || sid != owner {
		t.Fatalf("lock target: %+v %v %v", got, sid, err)
	}
	probe := lockTestTx(t, ctx, s.DB)
	assertRowLock(t, ctx, probe, probeTarget, target, true)
	assertRowLock(t, ctx, probe, probeService, owner, true)
	assertRowLock(t, ctx, probe, probeState, target, false)
	assertRowLock(t, ctx, probe, probeService, other, false)
	assertRowLock(t, ctx, probe, probeTarget, otherTarget, false)
	if err := writer.Commit(); err != nil {
		t.Fatal(err)
	}
	assertRowLock(t, ctx, probe, probeService, owner, false)
	assertRowLock(t, ctx, probe, probeTarget, target, false)
}

func TestFileManagedServiceLockScope(t *testing.T) {
	s := testStore(t)
	owner, target := newSvc(t, s, 1, 1)
	secondOwner, secondTarget := newSvc(t, s, 1, 1)
	manual, manualTarget := newSvc(t, s, 1, 1)
	deleted, deletedTarget := newSvc(t, s, 1, 1)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	if _, err := s.DB.ExecContext(ctx, `UPDATE alertflow_system.service_monitor_targets SET file_managed=TRUE WHERE target_id IN (?,?,?)`, target, secondTarget, deletedTarget); err != nil {
		t.Fatal(err)
	}
	if err := s.SoftDeleteService(ctx, deleted); err != nil {
		t.Fatal(err)
	}
	writer := lockTestTx(t, ctx, s.DB)
	probe := lockTestTx(t, ctx, s.DB)
	assertRowLock(t, ctx, probe, probeTarget, target, false)
	owners, err := lockFileManagedServices(ctx, writer)
	if err != nil || len(owners) != 2 || !owners[owner] || !owners[secondOwner] {
		t.Fatalf("file-managed owners: %v %v", owners, err)
	}
	assertRowLock(t, ctx, probe, probeManifest, 1, true)
	assertRowLock(t, ctx, probe, probeService, owner, true)
	assertRowLock(t, ctx, probe, probeService, secondOwner, true)
	assertRowLock(t, ctx, probe, probeService, manual, false)
	assertRowLock(t, ctx, probe, probeService, deleted, false)
	assertRowLock(t, ctx, probe, probeTarget, secondTarget, false)
	assertRowLock(t, ctx, probe, probeTarget, manualTarget, false)
	if err := writer.Rollback(); err != nil {
		t.Fatal(err)
	}
	assertRowLock(t, ctx, probe, probeManifest, 1, false)
	assertRowLock(t, ctx, probe, probeService, owner, false)
	assertRowLock(t, ctx, probe, probeService, secondOwner, false)
}
