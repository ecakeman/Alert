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
		// Two backend processes may start together, including on an empty database.
		if _, err := tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock(718039125)`); err != nil {
			return err
		}
		activeIDs := []string{}
		affected := make(map[uuid.UUID]bool)
		// Include services removed from the file and serialize retirement with their app/diagnosis callbacks.
		rows, err := tx.QueryContext(ctx, `SELECT s.service_id FROM system.services s
			WHERE s.deleted_at IS NULL AND EXISTS (
			    SELECT 1 FROM system.service_monitor_targets t WHERE t.service_id=s.service_id AND t.file_managed AND t.deleted_at IS NULL)
			ORDER BY s.service_id FOR UPDATE OF s`)
		if err != nil {
			return err
		}
		for rows.Next() {
			var id uuid.UUID
			if err := rows.Scan(&id); err != nil {
				rows.Close()
				return err
			}
			affected[id] = true
		}
		rows.Close()
		if err := rows.Err(); err != nil {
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
			UPDATE system.service_monitor_targets SET enabled=FALSE, deleted_at=$1, updated_at=$1
			WHERE file_managed AND deleted_at IS NULL AND NOT (target_id::text = ANY($2::text[]))`,
			now, activeIDs)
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

func ensureFileService(ctx context.Context, tx *sql.Tx, svc CreateServiceInput, now time.Time) (uuid.UUID, error) {
	var id uuid.UUID
	var producer string
	err := tx.QueryRowContext(ctx, `
		SELECT service_id, authority_producer_id FROM system.services
		WHERE service_key=$1 AND deleted_at IS NULL FOR UPDATE`, svc.ServiceKey).Scan(&id, &producer)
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
	_, err = tx.ExecContext(ctx, `UPDATE system.services SET name=$2, updated_at=$3 WHERE service_id=$1 AND name<>$2`,
		id, svc.Name, now)
	return id, err
}

func ensureFileTarget(ctx context.Context, tx *sql.Tx, serviceID uuid.UUID, t TargetInput, now time.Time) (uuid.UUID, error) {
	var id uuid.UUID
	var managed bool
	var raw []byte
	err := tx.QueryRowContext(ctx, `
		SELECT target_id, file_managed, config FROM system.service_monitor_targets
		WHERE service_id=$1 AND target_key=$2 AND deleted_at IS NULL FOR UPDATE`,
		serviceID, t.TargetKey).Scan(&id, &managed, &raw)
	if err == sql.ErrNoRows {
		id, err = insertTarget(ctx, tx, serviceID, t, now)
		if err != nil {
			return uuid.Nil, err
		}
		_, err = tx.ExecContext(ctx, `UPDATE system.service_monitor_targets SET file_managed=TRUE WHERE target_id=$1`, id)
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
		UPDATE system.service_monitor_targets
		SET target_name=$2, interval_ms=$3, timeout_ms=$4, failure_threshold=$5,
		    recovery_threshold=$6, is_required=$7, updated_at=$8
		WHERE target_id=$1 AND (target_name,interval_ms,timeout_ms,failure_threshold,recovery_threshold,is_required)
		 IS DISTINCT FROM ($2,$3,$4,$5,$6,$7)`,
		id, t.TargetName, t.IntervalMS, t.TimeoutMS, t.FailureThreshold, t.RecoveryThreshold, reqValue(t.Required), now)
	return id, err
}
