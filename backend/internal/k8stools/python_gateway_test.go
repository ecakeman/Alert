//go:build mcp_smoke

package k8stools

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

type boundScope []system.KubernetesToolTarget

func (s boundScope) DiagnosisKubernetesTargets(_ context.Context, task, episode uuid.UUID, gen, version int64) ([]system.KubernetesToolTarget, error) {
	if task.String() != "11111111-1111-1111-1111-111111111111" || episode.String() != "22222222-2222-2222-2222-222222222222" || gen != 3 || version != 7 {
		return nil, errors.New("unknown diagnosis task or version")
	}
	return s, nil
}

// Real Python MCP gateway and Go provider, backed by an isolated HTTP fixture in place of a cluster.
func TestPythonGatewayAgainstKubernetesAPI(t *testing.T) {
	f := newFixture()
	foreign := f.pod.DeepCopy()
	foreign.Name, foreign.UID, foreign.OwnerReferences = "foreign", "unrelated", nil
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodGet {
			t.Errorf("unexpected API request %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		switch r.URL.Path {
		case "/apis/apps/v1/namespaces/test/deployments/orders":
			_ = json.NewEncoder(w).Encode(f.dep)
		case "/apis/apps/v1/namespaces/test/replicasets":
			_ = json.NewEncoder(w).Encode(appsv1.ReplicaSetList{Items: []appsv1.ReplicaSet{*f.rs}})
		case "/api/v1/namespaces/test/pods":
			_ = json.NewEncoder(w).Encode(corev1.PodList{Items: []corev1.Pod{*f.pod, *foreign}})
		case "/apis/apps/v1/namespaces/test/replicasets/orders-rs":
			_ = json.NewEncoder(w).Encode(f.rs)
		case "/api/v1/namespaces/test/pods/orders-pod":
			_ = json.NewEncoder(w).Encode(f.pod)
		case "/api/v1/namespaces/test/pods/orders-pod/log":
			if r.URL.Query().Get("container") != "web" || r.URL.Query().Get("tailLines") != "5" {
				t.Errorf("unexpected log options %v", r.URL.Query())
			}
			w.Header().Set("Content-Type", "text/plain")
			_, _ = w.Write([]byte("fixture: database connection timed out"))
		default:
			t.Errorf("unexpected Kubernetes API path %s", r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	defer api.Close()
	kube, err := kubernetes.NewForConfig(&rest.Config{Host: api.URL, QPS: 50, Burst: 50})
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	mux.Handle("/internal/mcp/kubernetes", New(boundScope(f.scope.targets), kube, "test", "provider-token"))
	provider := httptest.NewServer(mux)
	defer provider.Close()

	root, err := filepath.Abs("../../..")
	if err != nil {
		t.Fatal(err)
	}
	python := filepath.Join(root, "agent", ".venv", "bin", "python")
	if _, err := os.Stat(python); os.IsNotExist(err) {
		python = "python3"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, python, "agent/tests/helpers/kubernetes_gateway_smoke.py", provider.URL+"/internal/mcp/kubernetes")
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(root, "agent", "src"))
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("Python MCP gateway: %v\n%s", err, output)
	}
}
