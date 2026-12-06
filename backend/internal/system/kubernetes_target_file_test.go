package system

import (
	"context"
	"os"
	"strings"
	"testing"
	"time"
)

const oneTarget = `namespace: shop
services:
  - service_key: orders
    name: Orders
    authority_producer_id: orders-app
    targets:
      - target_key: api
        resource_kind: Deployment
        resource_name: orders-api
`

func readTargets(t *testing.T, yaml string) *KubernetesTargetFile {
	t.Helper()
	file, err := ReadKubernetesTargetFile(strings.NewReader(yaml))
	if err != nil {
		t.Fatal(err)
	}
	return file
}

func TestKubernetesTargetFileValidation(t *testing.T) {
	target := readTargets(t, oneTarget).services[0].Targets[0]
	cfg, err := ParseKubernetesTargetConfig(target.Config)
	if err != nil || cfg.Namespace != "shop" || target.IntervalMS != 10000 || target.TimeoutMS != 3000 ||
		target.FailureThreshold != 3 || target.RecoveryThreshold != 2 {
		t.Fatalf("unexpected defaults: %+v, %+v, %v", target, cfg, err)
	}
	for name, input := range map[string]string{
		"missing services":  "namespace: shop",
		"missing namespace": strings.Replace(oneTarget, "namespace: shop", "", 1),
		"wrong namespace":   strings.Replace(oneTarget, "namespace: shop", "namespace: Bad.Space", 1),
		"unknown property":  oneTarget + "        api_server: http://elsewhere\n",
		"duplicate key":     oneTarget + "        target_key: duplicate\n",
		"duplicate service": oneTarget + strings.SplitN(oneTarget, "services:\n", 2)[1],
		"duplicate target":  oneTarget + strings.SplitN(oneTarget, "targets:\n", 2)[1],
		"duplicate workload": oneTarget +
			strings.Replace(strings.SplitN(oneTarget, "targets:\n", 2)[1], "target_key: api", "target_key: clone", 1),
		"multiple documents": oneTarget + "---\n" + oneTarget,
		"invalid threshold":  oneTarget + "        failure_threshold: -2\n",
		"zero interval":      oneTarget + "        interval_ms: 0\n",
		"overflow":           oneTarget + "        timeout_ms: 2147483648\n",
		"unsupported kind":   strings.Replace(oneTarget, "Deployment", "Pod", 1),
		"invalid workload":   strings.Replace(oneTarget, "resource_name: orders-api", "resource_name: Orders!", 1),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := ReadKubernetesTargetFile(strings.NewReader(input)); err == nil {
				t.Fatal("invalid manifest accepted")
			}
		})
	}
	f, err := os.Open("../../../deploy/kubernetes-targets.example.yaml")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := ReadKubernetesTargetFile(f); err != nil {
		t.Fatalf("shipped example: %v", err)
	}
}

func TestKubernetesTargetFileSyncPreservesStateAndScope(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	first := readTargets(t, oneTarget+"        failure_threshold: 1\n")
	if err := s.SyncKubernetesTargets(ctx, first); err != nil {
		t.Fatal(err)
	}
	due, err := s.ListDueTargets(ctx)
	if err != nil || len(due) != 1 {
		t.Fatalf("polling targets: %+v %v", due, err)
	}
	id, service := due[0].TargetID, due[0].ServiceID
	manual, err := s.CreateTarget(ctx, service, TargetInput{
		TargetKey: "legacy", TargetName: "HTTP", TargetType: "HTTP", Address: "http://localhost",
		IntervalMS: 1000, TimeoutMS: 200, FailureThreshold: 1, RecoveryThreshold: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	result, err := s.ApplyMonitorSample(ctx, sample(service, id, false, "unhealthy", time.Now()))
	if err != nil || !result.CreatedEpisode || result.AppStatus != StatusUnknown {
		t.Fatalf("Kubernetes signal: %+v %v", result, err)
	}
	ep, err := s.GetEpisode(ctx, result.EpisodeID)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode %+v %v", ep, err)
	}
	task := *ep.ActiveTaskID
	if ack, err := s.ReportTaskStarted(ctx, task, ep.EpisodeID, 1); err != nil || !ack.Accepted {
		t.Fatalf("starting diagnosis: %+v %v", ack, err)
	}
	updated := readTargets(t, oneTarget+"        interval_ms: 5000\n")
	for range 2 {
		if err := s.SyncKubernetesTargets(ctx, updated); err != nil {
			t.Fatal(err)
		}
	}
	target, err := s.getTarget(ctx, id)
	if err != nil || target.IntervalMS != 5000 || target.Status != StatusAbnormal || target.ConsecutiveFailures != 1 {
		t.Fatalf("history lost on update: %+v %v", target, err)
	}
	visible, err := s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, result.InputVersion)
	if err != nil || len(visible) != 1 || visible[0].TargetID != id || visible[0].Config.Namespace != "shop" {
		t.Fatalf("tool targets: %+v %v", visible, err)
	}
	if _, _, err := s.UpdateTarget(ctx, id, PatchTargetInput{Enabled: boolPtr(false)}); err != nil {
		t.Fatal(err)
	}
	if err := s.SyncKubernetesTargets(ctx, updated); err != nil {
		t.Fatal(err)
	}
	if target, err := s.getTarget(ctx, id); err != nil || target.Enabled {
		t.Fatalf("paused target re-enabled: %+v %v", target, err)
	}
	if err := s.SyncKubernetesTargets(ctx, readTargets(t, "namespace: shop\nservices: []")); err != nil {
		t.Fatal(err)
	}
	view, err := s.GetService(ctx, service)
	if err != nil || len(view.Targets) != 1 || view.Targets[0].TargetID != manual.TargetID {
		t.Fatalf("manual target not preserved: %+v %v", view, err)
	}
	var count int
	if err := s.DB.QueryRow(`SELECT count(*) FROM alertflow_system.service_monitor_points WHERE target_id=?`, id).Scan(&count); err != nil || count != 1 {
		t.Fatalf("historical points=%d err=%v", count, err)
	}
	visible, err = s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, result.InputVersion)
	if err != nil || len(visible) != 0 {
		t.Fatalf("retired workload still visible: %+v %v", visible, err)
	}
}

func TestKubernetesTargetFileConflictsRollBack(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	if err := s.SyncKubernetesTargets(ctx, readTargets(t, oneTarget)); err != nil {
		t.Fatal(err)
	}
	due, err := s.ListDueTargets(ctx)
	if err != nil || len(due) != 1 {
		t.Fatalf("targets: %+v %v", due, err)
	}
	_, err = s.CreateTarget(ctx, due[0].ServiceID, TargetInput{
		TargetKey: "manual", TargetName: "Manual", TargetType: "TCP", Address: "localhost:8000",
		IntervalMS: 1000, TimeoutMS: 500, FailureThreshold: 1, RecoveryThreshold: 1,
	})
	if err != nil {
		t.Fatal(err)
	}
	// Each failed sync tries to create another service before colliding on "orders".
	prefix := strings.ReplaceAll(oneTarget, "service_key: orders", "service_key: new")
	for name, conflict := range map[string]string{
		"other_resource": strings.Replace(oneTarget, "resource_name: orders-api", "resource_name: other", 1),
		"manual_target":  strings.Replace(oneTarget, "target_key: api", "target_key: manual", 1),
		"other_producer": strings.Replace(oneTarget, "producer_id: orders-app", "producer_id: other", 1),
	} {
		t.Run(name, func(t *testing.T) {
			file := readTargets(t, prefix+strings.SplitN(conflict, "services:\n", 2)[1])
			if err := s.SyncKubernetesTargets(ctx, file); err == nil {
				t.Fatalf("accepted %s", name)
			}
			_, n, err := s.ListServices(ctx, ServiceFilter{})
			if err != nil || n != 1 {
				t.Fatalf("partial sync: services=%d err=%v", n, err)
			}
		})
	}
}
