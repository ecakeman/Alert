package system

import (
	"context"
	"database/sql"
	"fmt"
	"time"

	"github.com/google/uuid"
)

// SyncKubernetesTargets applies a single manifest as a transaction. The API owns
// all other targets; even a key collision must never transfer that ownership.
func (s *Store) SyncKubernetesTargets(ctx context.Context, file *KubernetesTargetFile) error {
	if file == nil || file.Namespace == "" {
		return fmt.Errorf("Kubernetes target file is required")
	}
	now := s.now()
	return s.withTx(ctx, func(tx *sql.Tx) error {
		activeIDs := []string{}
		affected, err := lockFileManagedServices(ctx, tx)
		if err != nil {
			return err
		}
		for _, svc := range file.services {
			serviceID, err := ensureFileService(ctx, tx, svc, now)
			if err != nil {
				return fmt.Errorf("service %q: %w", svc.ServiceKey, err)
			}
			affected[serviceID] = true
			for _, t := range svc.Targets {
				id, err := ensureFileTarget(ctx, tx, serviceID, t, now)
				if err != nil {
					return fmt.Errorf("service %q, target %q: %w", svc.ServiceKey, t.TargetKey, err)
				}
				activeIDs = append(activeIDs, id.String())
			}
		}
		// Retire only rows this manifest created. Keep the IDs, points and episode history.
		_, err = tx.ExecContext(ctx, `
			UPDATE alertflow_system.service_monitor_targets SET enabled=FALSE, deleted_at=?, updated_at=?
			WHERE file_managed AND deleted_at IS NULL AND target_id NOT IN (SELECT j.id FROM JSON_TABLE(?, '$[*]' COLUMNS(id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin PATH '$')) AS j)`,
			now, now, string(jsonStringList(activeIDs)))
		if err != nil {
			return err
		}
		for id := range affected {
			if err := reconcileMonitorTargets(ctx, tx, id, now); err != nil {
				return err
			}
		}
		return nil
	})
}

// Serialize competing manifests even on an empty database. Discover owners
// with a consistent read, then take primary-key locks in service_id order.
// Only another manifest can add file-managed targets while the API can retire them.
func lockFileManagedServices(ctx context.Context, tx *sql.Tx) (map[uuid.UUID]bool, error) {
	var lockID int
	if err := tx.QueryRowContext(ctx, `SELECT id FROM alertflow_system.manifest_lock WHERE id=1 FOR UPDATE`).Scan(&lockID); err != nil {
		return nil, err
	}
	rows, err := tx.QueryContext(ctx, `SELECT s.service_id FROM alertflow_system.services s
		WHERE s.deleted_at IS NULL AND EXISTS (
		    SELECT 1 FROM alertflow_system.service_monitor_targets t
		    WHERE t.service_id=s.service_id AND t.file_managed AND t.deleted_at IS NULL)
		ORDER BY s.service_id`)
	if err != nil {
		return nil, err
	}
	var candidates []uuid.UUID
	for rows.Next() {
		var id uuid.UUID
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return nil, err
		}
		candidates = append(candidates, id)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}
	affected := make(map[uuid.UUID]bool, len(candidates))
	for _, id := range candidates {
		var owner uuid.UUID
		err := tx.QueryRowContext(ctx, `SELECT service_id FROM alertflow_system.services
			WHERE service_id=? AND deleted_at IS NULL AND EXISTS (
			    SELECT 1 FROM alertflow_system.service_monitor_targets
			    WHERE service_id=? AND file_managed AND deleted_at IS NULL)
			FOR UPDATE`, id, id).Scan(&owner)
		if err == sql.ErrNoRows {
			continue
		}
		if err != nil {
			return nil, err
		}
		affected[owner] = true
	}
	return affected, nil
}

func ensureFileService(ctx context.Context, tx *sql.Tx, svc CreateServiceInput, now time.Time) (uuid.UUID, error) {
	var id uuid.UUID
	var producer string
	err := tx.QueryRowContext(ctx, `
		SELECT service_id, authority_producer_id FROM alertflow_system.services
		WHERE service_key=? AND deleted_at IS NULL FOR UPDATE`, svc.ServiceKey).Scan(&id, &producer)
	if err == sql.ErrNoRows {
		id = uuid.New()
		return id, insertService(ctx, tx, id, svc, now)
	}
	if err != nil {
		return uuid.Nil, err
	}
	if producer != svc.AuthorityProducerID {
		return uuid.Nil, fmt.Errorf("authority_producer_id conflicts with the registered application")
	}
	// Never enable a paused service on restart or reset either source state.
	_, err = tx.ExecContext(ctx, `UPDATE alertflow_system.services SET name=?, updated_at=? WHERE service_id=? AND name<>?`,
		svc.Name, now, id, svc.Name)
	return id, err
}

func ensureFileTarget(ctx context.Context, tx *sql.Tx, serviceID uuid.UUID, t TargetInput, now time.Time) (uuid.UUID, error) {
	var id uuid.UUID
	var managed bool
	var raw []byte
	err := tx.QueryRowContext(ctx, `
		SELECT target_id, file_managed, config FROM alertflow_system.service_monitor_targets
		WHERE service_id=? AND target_key=? AND deleted_at IS NULL FOR UPDATE`,
		serviceID, t.TargetKey).Scan(&id, &managed, &raw)
	if err == sql.ErrNoRows {
		id, err = insertTarget(ctx, tx, serviceID, t, now)
		if err != nil {
			return uuid.Nil, err
		}
		_, err = tx.ExecContext(ctx, `UPDATE alertflow_system.service_monitor_targets SET file_managed=TRUE WHERE target_id=?`, id)
		return id, err
	}
	if err != nil {
		return uuid.Nil, err
	}
	if !managed {
		return uuid.Nil, fmt.Errorf("target_key already belongs to a manually registered target")
	}
	old, err := ParseKubernetesTargetConfig(raw)
	if err != nil {
		return uuid.Nil, err
	}
	want, err := ParseKubernetesTargetConfig(t.Config)
	if err != nil {
		return uuid.Nil, err
	}
	if old != want {
		return uuid.Nil, fmt.Errorf("target_key identifies %s/%s in %s; use a new key for a different workload",
			old.ResourceKind, old.ResourceName, old.Namespace)
	}
	_, err = tx.ExecContext(ctx, `
		UPDATE alertflow_system.service_monitor_targets
		SET target_name=?, interval_ms=?, timeout_ms=?, failure_threshold=?,
		    recovery_threshold=?, is_required=?, updated_at=?
		WHERE target_id=? AND NOT ((target_name,interval_ms,timeout_ms,failure_threshold,recovery_threshold,is_required)
		 <=> (?,?,?,?,?,?))`,
		t.TargetName, t.IntervalMS, t.TimeoutMS, t.FailureThreshold, t.RecoveryThreshold, reqValue(t.Required), now, id, t.TargetName, t.IntervalMS, t.TimeoutMS, t.FailureThreshold, t.RecoveryThreshold, reqValue(t.Required))
	return id, err
}
