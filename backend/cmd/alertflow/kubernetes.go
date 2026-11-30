package main

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"strconv"

	"github.com/ecakeman/alertflow/backend/internal/monitor"
	"github.com/ecakeman/alertflow/backend/internal/system"
	"k8s.io/apimachinery/pkg/util/validation"
)

func configureKubernetes(ctx context.Context, store *system.Store, log *slog.Logger) (*monitor.K8sObserver, error) {
	enabled, err := strconv.ParseBool(env("ALERTFLOW_K8S_ENABLED", "false"))
	if err != nil {
		return nil, fmt.Errorf("ALERTFLOW_K8S_ENABLED must be true or false")
	}
	namespace := os.Getenv("ALERTFLOW_K8S_NAMESPACE")
	path, kubeContext := os.Getenv("ALERTFLOW_K8S_KUBECONFIG"), os.Getenv("ALERTFLOW_K8S_CONTEXT")
	if kubeContext != "" && path == "" {
		return nil, fmt.Errorf("ALERTFLOW_K8S_CONTEXT requires ALERTFLOW_K8S_KUBECONFIG")
	}
	if namespace != "" && len(validation.IsDNS1123Label(namespace)) != 0 {
		return nil, fmt.Errorf("ALERTFLOW_K8S_NAMESPACE is not a valid Kubernetes namespace")
	}
	if filename := os.Getenv("ALERTFLOW_K8S_TARGETS_FILE"); filename != "" {
		f, err := os.Open(filename)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		targets, err := system.ReadKubernetesTargetFile(f)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", filename, err)
		}
		if namespace != "" && namespace != targets.Namespace {
			return nil, fmt.Errorf("ALERTFLOW_K8S_NAMESPACE %q differs from target file namespace %q", namespace, targets.Namespace)
		}
		namespace = targets.Namespace
		if err := store.SyncKubernetesTargets(ctx, targets); err != nil {
			return nil, fmt.Errorf("%s: %w", filename, err)
		}
		log.Info("kubernetes targets synchronized", "file", filename, "namespace", namespace)
	}
	return monitor.NewK8sObserver(enabled, namespace, path, kubeContext, log), nil
}
