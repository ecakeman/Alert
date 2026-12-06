package api

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/k8stools"
	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
	appsv1 "k8s.io/api/apps/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// 接通 HTTP 路由、真实任务作用域和 MySQL 生命周期；K8s 使用模拟客户端。
func TestKubernetesEvidenceDoesNotChangeHealthOrCloseDiagnosis(t *testing.T) {
	api := testAPI(t)
	ctx := context.Background()
	service, err := api.Store.CreateService(ctx, system.CreateServiceInput{
		ServiceKey: "kube-" + uuid.NewString()[:8], Name: "orders", AuthorityProducerID: "orders-app",
		Targets: []system.TargetInput{{TargetKey: "orders", TargetName: "orders", TargetType: "KUBERNETES", Config: json.RawMessage(`{"resource_kind":"Deployment","resource_name":"orders"}`), IntervalMS: 1000, TimeoutMS: 200, FailureThreshold: 1, RecoveryThreshold: 1}},
	})
	if err != nil {
		t.Fatal(err)
	}
	appEvent := func(health string) {
		ev := system.AppEvent{EventID: uuid.NewString(), ProducerID: "orders-app", EventTime: time.Now(), EventKind: "HEALTH_STATUS", HealthStatus: health, SchemaVersion: 1, Payload: json.RawMessage(`{"reason":"application status"}`)}
		raw, _ := json.Marshal(ev)
		if result, err := api.Store.ApplyAppEvent(ctx, service.ServiceID, ev, raw); err != nil || result.Status != 200 {
			t.Fatalf("app=%+v %v", result, err)
		}
	}
	appEvent(system.StatusAbnormal)
	var episodeID uuid.UUID
	if err := api.Store.DB.QueryRow(`SELECT episode_id FROM alertflow_system.episodes WHERE service_id=?`, service.ServiceID).Scan(&episodeID); err != nil {
		t.Fatal(err)
	}
	ep, err := api.Store.GetEpisode(ctx, episodeID)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	taskID := *ep.ActiveTaskID
	if ack, err := api.Store.ReportTaskStarted(ctx, taskID, episodeID, 1); err != nil || !ack.Accepted {
		t.Fatalf("start=%+v err=%v", ack, err)
	}
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "orders", Namespace: "test", UID: "deployment-1"}, Status: appsv1.DeploymentStatus{AvailableReplicas: 1, ReadyReplicas: 1}}
	api.KubernetesTools = k8stools.New(api.Store, fake.NewSimpleClientset(dep), "test", "test-provider-token")
	handler := api.Handler()
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": map[string]any{"name": "get_workloads", "arguments": map[string]any{"_context": map[string]any{"task_id": taskID, "episode_id": episodeID, "execution_generation": 1, "input_version": 1}}}})
	query := func() string {
		req := httptest.NewRequest(http.MethodPost, "/internal/mcp/kubernetes", bytes.NewReader(body))
		req.Header.Set("Authorization", "Bearer test-provider-token")
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != 200 {
			t.Fatalf("tool HTTP=%d %s", rec.Code, rec.Body.String())
		}
		return rec.Body.String()
	}
	if response := query(); !strings.Contains(response, `"isError":false`) || !strings.Contains(response, service.Targets[0].TargetID.String()) {
		t.Fatal(response)
	}
	after, err := api.Store.GetEpisode(ctx, episodeID)
	if err != nil || after.InputVersion != ep.InputVersion || after.MonitorStatus != system.StatusUnknown || after.AppStatus != system.StatusAbnormal || after.ResolutionPending {
		t.Fatalf("evidence changed business state: %+v %v", after, err)
	}
	var points int
	if err := api.Store.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.service_monitor_points WHERE service_id=?`, service.ServiceID).Scan(&points); err != nil || points != 0 {
		t.Fatalf("tool wrote samples: %d %v", points, err)
	}
	if ack, err := api.Store.CompleteTask(ctx, system.CompleteInput{TaskID: taskID, EpisodeID: episodeID, TaskType: system.TaskDiagnosis, Generation: 1, Outcome: "SUCCEEDED", ProcessedInputVersion: 1}); err != nil || !ack.Accepted {
		t.Fatalf("diagnosis=%+v %v", ack, err)
	}
	after, err = api.Store.GetEpisode(ctx, episodeID)
	if err != nil || after.Status != system.EpisodeActive {
		t.Fatalf("diagnosis completion closed ongoing fault: %+v %v", after, err)
	}
	if response := query(); !strings.Contains(response, "TASK_NOT_VISIBLE") || !strings.Contains(response, `"isError":true`) {
		t.Fatalf("completed task retained tool access: %s", response)
	}
	monitor := func(ok bool) {
		class := "unhealthy"
		if ok {
			class = "healthy"
		}
		result, err := api.Store.ApplyMonitorSamples(ctx, []system.MonitorSample{{ServiceID: service.ServiceID, TargetID: service.Targets[0].TargetID, ObservedAt: time.Now(), Success: ok, StatusClass: class}})
		if err != nil || result.EpisodeID != episodeID {
			t.Fatalf("monitor=%+v %v", result, err)
		}
	}
	monitor(false)
	appEvent(system.StatusNormal)
	after, _ = api.Store.GetEpisode(ctx, episodeID)
	if after.ResolutionPending || after.Status != system.EpisodeActive {
		t.Fatalf("APP-only recovery closed fault: %+v", after)
	}
	monitor(true)
	for i := 0; i < 5; i++ {
		current, err := api.Store.GetEpisode(ctx, episodeID)
		if err != nil {
			t.Fatal(err)
		}
		if current.Status == system.EpisodeResolved {
			if current.ActiveTaskType != system.TaskArchive {
				t.Fatalf("resolved without archive: %+v", current)
			}
			return
		}
		if !current.ResolutionPending || current.ActiveTaskID == nil {
			t.Fatalf("invalid closing state: %+v", current)
		}
		var version, generation int64
		if err := api.Store.DB.QueryRow(`SELECT input_version_to,execution_generation FROM alertflow_system.agent_tasks WHERE task_id=?`, *current.ActiveTaskID).Scan(&version, &generation); err != nil {
			t.Fatal(err)
		}
		ack, err := api.Store.CompleteTask(ctx, system.CompleteInput{TaskID: *current.ActiveTaskID, EpisodeID: episodeID, TaskType: system.TaskDiagnosis, Generation: generation, Outcome: "SUCCEEDED", ProcessedInputVersion: version})
		if err != nil || !ack.Accepted {
			t.Fatalf("closing diagnosis=%+v %v", ack, err)
		}
	}
	t.Fatal("final diagnosis did not start archive")
}
