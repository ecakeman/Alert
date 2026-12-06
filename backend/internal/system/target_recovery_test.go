package system

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestManifestChangeInvalidatesUnconfirmedRecovery(t *testing.T) {
	for _, change := range []string{"add", "replace", "retire"} {
		t.Run(change, func(t *testing.T) {
			s := testStore(t)
			ctx := context.Background()
			sync := func(manifest string) {
				t.Helper()
				if err := s.SyncKubernetesTargets(ctx, readTargets(t, manifest)); err != nil {
					t.Fatal(err)
				}
			}
			sync(oneTarget + "        recovery_threshold: 1\n")
			due, err := s.ListDueTargets(ctx)
			if err != nil || len(due) != 1 {
				t.Fatalf("initial targets: %v %v", due, err)
			}
			id, svc := due[0].TargetID, due[0].ServiceID
			if _, err := s.ApplyMonitorSample(ctx, sample(svc, id, true, "healthy", time.Now())); err != nil {
				t.Fatal(err)
			}
			send := func(id, state string) EventResult {
				t.Helper()
				raw, event := appBody(id, "HEALTH_STATUS", state, nil)
				event.ProducerID = "orders-app"
				raw, _ = json.Marshal(event)
				result, err := s.ApplyAppEvent(ctx, svc, event, raw)
				if err != nil || result.Status != 200 {
					t.Fatalf("app: %+v %v", result, err)
				}
				return result
			}
			opened := send("down", StatusAbnormal)
			episode := uuid.MustParse(opened.Body["episode_id"].(string))
			if res := send("up", StatusNormal); res.Body["resolution_pending"] != true {
				t.Fatalf("old target should initially permit recovery: %+v", res)
			}
			workload := "      - target_key: worker\n        resource_kind: Deployment\n        resource_name: worker\n        recovery_threshold: 2\n"
			switch change {
			case "add":
				sync(oneTarget + workload)
			case "replace":
				sync(strings.Split(oneTarget, "      - target_key:")[0] + workload)
			case "retire":
				sync("namespace: shop\nservices: []")
			}
			// Completing the previously frozen final version must not archive on stale health.
			completePendingDiagnoses(t, s, episode)
			ep, err := s.GetEpisode(ctx, episode)
			if err != nil || ep.Status != EpisodeActive || ep.ResolutionPending || ep.FinalInputVersion != nil {
				t.Fatalf("configuration change allowed old recovery: %+v %v", ep, err)
			}
			if res := send("still-up", StatusNormal); res.Body["resolution_pending"] != false {
				t.Fatalf("app alone must not confirm the new scope: %+v", res)
			}
			if change == "retire" {
				return
			}
			view, err := s.GetService(ctx, svc)
			if err != nil || view.MonitorStatus != StatusUnknown {
				t.Fatalf("new target requires confirmation: %+v %v", view, err)
			}
			for _, target := range view.Targets {
				if target.TargetKey == "worker" {
					for i := 1; i <= 2; i++ {
						result, err := s.ApplyMonitorSample(ctx, sample(svc, target.TargetID, true, "healthy", time.Now()))
						if err != nil || (result.MonitorStatus == StatusNormal) != (i == 2) {
							t.Fatalf("confirmation %d: %+v %v", i, result, err)
						}
					}
				}
			}
			completePendingDiagnoses(t, s, episode)
			ep, err = s.GetEpisode(ctx, episode)
			if err != nil || ep.Status != EpisodeResolved || ep.ActiveTaskType != TaskArchive {
				t.Fatalf("confirmed recovery must archive after final diagnosis: %+v %v", ep, err)
			}
		})
	}
}

func TestTargetEditsRequireCurrentEvidence(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	svc, id := newSvc(t, s, 1, 2)
	check := func(want string) {
		t.Helper()
		view, err := s.GetService(ctx, svc)
		if err != nil || view.MonitorStatus != want {
			t.Fatalf("monitor should be %s: %+v %v", want, view, err)
		}
	}
	confirm := func() {
		t.Helper()
		for i := 0; i < 2; i++ {
			if _, err := s.ApplyMonitorSample(ctx, sample(svc, id, true, "healthy", time.Now())); err != nil {
				t.Fatal(err)
			}
			if i == 0 {
				check(StatusUnknown)
			}
		}
		check(StatusNormal)
	}
	patch := func(input PatchTargetInput) {
		t.Helper()
		if _, _, err := s.UpdateTarget(ctx, id, input); err != nil {
			t.Fatal(err)
		}
	}
	confirm()
	second, err := s.CreateTarget(ctx, svc, TargetInput{
		TargetKey: "second", TargetName: "second", TargetType: "TCP", Address: "other:8000",
		Required: boolPtr(false), IntervalMS: 1000, TimeoutMS: 100, FailureThreshold: 1, RecoveryThreshold: 2,
	})
	if err != nil {
		t.Fatal(err)
	}
	check(StatusNormal) // An unconfirmed optional target does not block recovery.
	if _, _, err := s.UpdateTarget(ctx, second.TargetID, PatchTargetInput{Required: boolPtr(true)}); err != nil {
		t.Fatal(err)
	}
	check(StatusUnknown)
	if _, err := s.SoftDeleteTarget(ctx, second.TargetID); err != nil {
		t.Fatal(err)
	}
	check(StatusNormal) // The remaining required target already reached its threshold.
	patch(PatchTargetInput{Enabled: boolPtr(false)})
	check(StatusUnknown)
	patch(PatchTargetInput{Enabled: boolPtr(true)})
	check(StatusUnknown)
	confirm()
	address := "http://other/health"
	patch(PatchTargetInput{Address: &address})
	check(StatusUnknown)
	confirm()
}

func completePendingDiagnoses(t *testing.T, s *Store, episode uuid.UUID) {
	t.Helper()
	ctx := context.Background()
	for range 5 {
		ep, err := s.GetEpisode(ctx, episode)
		if err != nil {
			t.Fatal(err)
		}
		if ep.ActiveTaskID == nil || ep.ActiveTaskType != TaskDiagnosis {
			return
		}
		var to, gen int64
		if err := s.DB.QueryRow(`SELECT input_version_to, execution_generation FROM alertflow_system.agent_tasks WHERE task_id=?`, *ep.ActiveTaskID).Scan(&to, &gen); err != nil {
			t.Fatal(err)
		}
		ack, err := s.CompleteTask(ctx, CompleteInput{
			TaskID: *ep.ActiveTaskID, EpisodeID: episode, TaskType: TaskDiagnosis,
			Generation: gen, Outcome: "SUCCEEDED", ProcessedInputVersion: to,
		})
		if err != nil || !ack.Accepted {
			t.Fatalf("completion: %+v %v", ack, err)
		}
	}
	t.Fatal("diagnoses did not drain")
}
