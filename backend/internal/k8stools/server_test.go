package k8stools

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
	ktesting "k8s.io/client-go/testing"
)

type testScope struct {
	targets               []system.KubernetesToolTarget
	err                   error
	calls                 int
	lastTask, lastEpisode uuid.UUID
	generation, version   int64
}

func (s *testScope) DiagnosisKubernetesTargets(_ context.Context, task, episode uuid.UUID, gen, version int64) ([]system.KubernetesToolTarget, error) {
	s.calls++
	s.lastTask, s.lastEpisode, s.generation, s.version = task, episode, gen, version
	return s.targets, s.err
}

type fixture struct {
	scope  *testScope
	client *fake.Clientset
	server *Server
	target uuid.UUID
	dep    *appsv1.Deployment
	rs     *appsv1.ReplicaSet
	pod    *corev1.Pod
}

func owner(kind, name string, uid types.UID) []metav1.OwnerReference {
	yes := true
	return []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: kind, Name: name, UID: uid, Controller: &yes}}
}
func newFixture() fixture {
	id := uuid.New()
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "orders", Namespace: "test", UID: "dep-1"}, Spec: appsv1.DeploymentSpec{Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": "orders"}}, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "web", Image: "orders:v1", Env: []corev1.EnvVar{{Name: "PASSWORD", Value: "DONT_EXPOSE"}}}}}}}}
	rs := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: "orders-rs", Namespace: "test", UID: "rs-1", Labels: map[string]string{"app": "orders"}, OwnerReferences: owner("Deployment", dep.Name, dep.UID)}}
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "orders-pod", Namespace: "test", UID: "pod-1", Labels: map[string]string{"app": "orders"}, OwnerReferences: owner("ReplicaSet", rs.Name, rs.UID)}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "web", Image: "orders:v1", Env: []corev1.EnvVar{{Name: "PASSWORD", Value: "DONT_EXPOSE"}}}}}, Status: corev1.PodStatus{Phase: corev1.PodRunning}}
	scope := &testScope{targets: []system.KubernetesToolTarget{{TargetID: id, TargetKey: "orders", Config: system.KubernetesTargetConfig{ResourceKind: "Deployment", ResourceName: "orders"}}}}
	client := fake.NewSimpleClientset(dep, rs, pod)
	return fixture{scope: scope, client: client, server: New(scope, client, "test", "provider-token"), target: id, dep: dep, rs: rs, pod: pod}
}

func callTool(t *testing.T, server *Server, name string, arguments map[string]any) (map[string]any, bool) {
	t.Helper()
	if arguments == nil {
		arguments = map[string]any{}
	}
	arguments["_context"] = map[string]any{"task_id": "11111111-1111-1111-1111-111111111111", "episode_id": "22222222-2222-2222-2222-222222222222", "execution_generation": 3, "input_version": 7}
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": map[string]any{"name": name, "arguments": arguments}})
	req := httptest.NewRequest(http.MethodPost, "/internal/mcp/kubernetes", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer provider-token")
	rec := httptest.NewRecorder()
	server.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("HTTP %d %s", rec.Code, rec.Body.String())
	}
	var rpc struct {
		Result struct {
			Content []struct {
				Text string `json:"text"`
			} `json:"content"`
			IsError bool `json:"isError"`
		} `json:"result"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &rpc); err != nil {
		t.Fatal(err)
	}
	if len(rpc.Result.Content) != 1 {
		t.Fatalf("invalid result %s", rec.Body.String())
	}
	var result map[string]any
	if err := json.Unmarshal([]byte(rpc.Result.Content[0].Text), &result); err != nil {
		t.Fatal(err)
	}
	return result, rpc.Result.IsError
}

func TestProviderAuthenticationAndCatalog(t *testing.T) {
	f := newFixture()
	for _, token := range []string{"", "Bearer wrong"} {
		r := httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`))
		r.Header.Set("Authorization", token)
		w := httptest.NewRecorder()
		f.server.ServeHTTP(w, r)
		if w.Code != 401 {
			t.Fatalf("token accepted: %d", w.Code)
		}
	}
	if f.scope.calls != 0 {
		t.Fatal("unauthorized request reached task store")
	}
	for _, tc := range []struct{ method, params string }{{"initialize", `{"protocolVersion":"2025-11-25"}`}, {"tools/list", `{}`}} {
		r := httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"`+tc.method+`","params":`+tc.params+`}`))
		r.Header.Set("Authorization", "Bearer provider-token")
		w := httptest.NewRecorder()
		f.server.ServeHTTP(w, r)
		if w.Code != 200 || strings.Contains(w.Body.String(), `"error"`) {
			t.Fatalf("%s: %s", tc.method, w.Body.String())
		}
		if tc.method == "tools/list" && (!strings.Contains(w.Body.String(), `"get_logs"`) || !strings.Contains(w.Body.String(), `"_context"`)) {
			t.Fatal(w.Body.String())
		}
	}
}

func TestMismatchedTargetNamespaceDoesNotReadCluster(t *testing.T) {
	f := newFixture()
	f.scope.targets[0].Config.Namespace = "other"
	result, failed := callTool(t, f.server, "get_workloads", nil)
	if !failed || result["error_code"] != "NAMESPACE_MISMATCH" || len(f.client.Actions()) != 0 {
		t.Fatalf("out-of-scope namespace: result=%+v, actions=%v", result, f.client.Actions())
	}
}

func TestWorkloadEvidenceUsesTrustedTargetsAndOmitsEnvironment(t *testing.T) {
	f := newFixture()
	result, bad := callTool(t, f.server, "get_workloads", nil)
	encoded, _ := json.Marshal(result)
	if bad || !strings.Contains(string(encoded), f.target.String()) || strings.Contains(string(encoded), "DONT_EXPOSE") || strings.Contains(string(encoded), "PASSWORD") {
		t.Fatalf("workloads=%s error=%v", encoded, bad)
	}
	if f.scope.generation != 3 || f.scope.version != 7 || f.scope.lastTask.String() != "11111111-1111-1111-1111-111111111111" {
		t.Fatalf("scope was not validated: %+v", f.scope)
	}
	for _, args := range []map[string]any{{"target_id": uuid.NewString()}, {"target_id": f.target.String(), "namespace": "other"}} {
		if _, bad := callTool(t, f.server, "list_pods", args); !bad {
			t.Fatal("untrusted scope accepted")
		}
	}
	f.scope.err = errors.New("stale task generation")
	before := len(f.client.Actions())
	result, bad = callTool(t, f.server, "get_workloads", nil)
	if !bad || result["error_code"] != "TASK_NOT_VISIBLE" || len(f.client.Actions()) != before {
		t.Fatalf("stale task made Kubernetes request: %+v", result)
	}
}

func TestPodsRequireControllerUIDNotOnlyMatchingLabels(t *testing.T) {
	f := newFixture()
	foreign := f.pod.DeepCopy()
	foreign.Name = "foreign"
	foreign.UID = "foreign-pod"
	foreign.OwnerReferences = owner("ReplicaSet", "foreign-rs", "foreign-rs")
	if _, err := f.client.CoreV1().Pods("test").Create(context.Background(), foreign, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	result, bad := callTool(t, f.server, "list_pods", map[string]any{"target_id": f.target.String()})
	pods := result["pods"].([]any)
	if bad || len(pods) != 1 || pods[0].(map[string]any)["pod_name"] != "orders-pod" {
		t.Fatalf("owned pods=%+v", result)
	}
	result, bad = callTool(t, f.server, "get_logs", map[string]any{"target_id": f.target.String(), "pod_name": "foreign", "container": "web"})
	if !bad {
		t.Fatalf("foreign logs accepted %+v", result)
	}
	// 同名 ReplicaSet 被重建后 UID 不同，也不能把旧 Pod 当作新资源的成员。
	f.rs.UID = "replacement-rs"
	if _, err := f.client.AppsV1().ReplicaSets("test").Update(context.Background(), f.rs, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, bad = callTool(t, f.server, "get_events", map[string]any{"target_id": f.target.String(), "pod_name": f.pod.Name}); !bad {
		t.Fatal("old Pod owner UID accepted")
	}
}

func TestEvidenceDoesNotPretendPartialListsAreComplete(t *testing.T) {
	f := newFixture()
	f.client.PrependReactor("list", "pods", func(ktesting.Action) (bool, runtime.Object, error) {
		return true, &corev1.PodList{ListMeta: metav1.ListMeta{Continue: "next"}, Items: []corev1.Pod{*f.pod}}, nil
	})
	result, bad := callTool(t, f.server, "list_pods", map[string]any{"target_id": f.target.String()})
	if !bad || result["error_code"] != "RESULT_LIMIT" {
		t.Fatalf("partial result=%+v bad=%v", result, bad)
	}
}

func TestEventsFilterByVerifiedObjectUID(t *testing.T) {
	f := newFixture()
	f.client.PrependReactor("list", "events", func(action ktesting.Action) (bool, runtime.Object, error) {
		list := action.(ktesting.ListAction)
		if list.GetListRestrictions().Fields.String() != "involvedObject.uid=pod-1" {
			t.Errorf("selector=%s", list.GetListRestrictions().Fields.String())
		}
		return true, &corev1.EventList{Items: []corev1.Event{{InvolvedObject: corev1.ObjectReference{UID: "pod-1"}, Reason: "BackOff", Message: "restart failed"}, {InvolvedObject: corev1.ObjectReference{UID: "other"}, Message: "not visible"}}}, nil
	})
	result, bad := callTool(t, f.server, "get_events", map[string]any{"target_id": f.target.String(), "pod_name": f.pod.Name})
	if bad || len(result["events"].([]any)) != 1 {
		t.Fatalf("events=%+v", result)
	}
}

func TestLogRequestIsBoundedAndSelectsContainer(t *testing.T) {
	f := newFixture()
	logCalls := 0
	replaceOnLog, podReplaced := false, false
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/apis/apps/v1/namespaces/test/deployments/orders":
			_ = json.NewEncoder(w).Encode(f.dep)
		case "/apis/apps/v1/namespaces/test/replicasets/orders-rs":
			_ = json.NewEncoder(w).Encode(f.rs)
		case "/api/v1/namespaces/test/pods/orders-pod":
			pod := f.pod.DeepCopy()
			if podReplaced {
				pod.UID = "replacement-pod"
			}
			_ = json.NewEncoder(w).Encode(pod)
		case "/api/v1/namespaces/test/pods/orders-pod/log":
			logCalls++
			if replaceOnLog {
				podReplaced = true
			}
			q := r.URL.Query()
			if q.Get("container") != "web" || q.Get("previous") != "true" || q.Get("tailLines") != "25" || q.Get("sinceSeconds") != "120" || q.Get("limitBytes") != "65537" || q.Get("timestamps") != "true" {
				t.Errorf("log options: %v", q)
			}
			_, _ = w.Write([]byte(strings.Repeat("x", maxLogBytes+100)))
		default:
			t.Errorf("unexpected API %s", r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	defer api.Close()
	client, err := kubernetes.NewForConfig(&rest.Config{Host: api.URL})
	if err != nil {
		t.Fatal(err)
	}
	f.server.client = client
	result, bad := callTool(t, f.server, "get_logs", map[string]any{"target_id": f.target.String(), "pod_name": f.pod.Name, "container": "web", "previous": true, "tail_lines": 25, "since_seconds": 120})
	if bad || result["truncated"] != true || len(result["text"].(string)) != maxLogBytes || logCalls != 1 {
		t.Fatalf("logs error=%v calls=%d truncated=%v", bad, logCalls, result["truncated"])
	}
	for _, args := range []map[string]any{
		{"target_id": f.target.String(), "pod_name": f.pod.Name, "container": "web", "tail_lines": 501},
		{"target_id": f.target.String(), "pod_name": f.pod.Name, "container": "wrong"},
		{"target_id": f.target.String(), "pod_name": f.pod.Name, "container": "web", "since_seconds": 0},
	} {
		if _, bad := callTool(t, f.server, "get_logs", args); !bad {
			t.Fatal("invalid log options accepted")
		}
	}
	if logCalls != 1 {
		t.Fatal("invalid options reached log endpoint")
	}
	replaceOnLog = true
	result, bad = callTool(t, f.server, "get_logs", map[string]any{"target_id": f.target.String(), "pod_name": f.pod.Name, "container": "web", "previous": true, "tail_lines": 25, "since_seconds": 120})
	if !bad || result["error_code"] != "RESOURCE_CHANGED" || result["text"] != nil {
		t.Fatalf("replacement Pod logs were returned: %+v", result)
	}
}
