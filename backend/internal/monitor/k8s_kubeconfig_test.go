package monitor

import (
	"context"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
)

func TestKubeconfigContextAndTargetNamespace(t *testing.T) {
	var requests atomic.Int32
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.Method != http.MethodGet || r.URL.Path != "/apis/apps/v1/namespaces/shop/deployments" ||
			r.Header.Get("Authorization") != "Bearer fixture-token" {
			t.Errorf("unexpected request: %s %s, or incorrect fixture credentials", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"apiVersion":"apps/v1","kind":"DeploymentList","items":[{"metadata":{"name":"orders","namespace":"shop"},"spec":{"replicas":1},"status":{"availableReplicas":1}}]}`)
	}))
	defer api.Close()
	ca := base64.StdEncoding.EncodeToString(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: api.Certificate().Raw}))
	path := filepath.Join(t.TempDir(), "kubeconfig")
	config := fmt.Sprintf(`apiVersion: v1
kind: Config
clusters:
  - name: default
    cluster: {server: https://current.invalid}
  - name: fixture
    cluster: {server: %s, certificate-authority-data: %s}
contexts:
  - name: default
    context: {cluster: default, user: fixture}
  - name: selected
    context: {cluster: fixture, user: fixture, namespace: ignored-by-observer}
current-context: default
users:
  - name: fixture
    user: {token: fixture-token}
`, api.URL, ca)
	if err := os.WriteFile(path, []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	current, err := observerConfig(path, "")
	if err != nil || current.Host != "https://current.invalid" {
		t.Fatalf("wrong default context: %v", err)
	}
	observer := NewK8sObserver(true, "shop", path, "selected", nil)
	target := system.DueTarget{TargetType: "KUBERNETES", Timeout: 2 * time.Second,
		Config: []byte(`{"resource_kind":"Deployment","resource_name":"orders","namespace":"shop"}`)}
	sample, err := observer.Probe(context.Background(), target)
	if err != nil || !sample.Success {
		t.Fatalf("configured observer: %+v %v", sample, err)
	}
	target.Config = []byte(`{"resource_kind":"Deployment","resource_name":"orders","namespace":"another"}`)
	if _, err := observer.Probe(context.Background(), target); err == nil || requests.Load() != 1 {
		t.Fatalf("namespace mismatch should make no request: requests=%d, err=%v", requests.Load(), err)
	}
	if _, err := observerConfig(path, "missing"); err == nil {
		t.Fatal("missing context accepted")
	}
}
