package main

import (
	"context"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/api"
	"github.com/ecakeman/alertflow/backend/internal/cache"
	"github.com/ecakeman/alertflow/backend/internal/db"
	"github.com/ecakeman/alertflow/backend/internal/gateway"
	"github.com/ecakeman/alertflow/backend/internal/k8stools"
	"github.com/ecakeman/alertflow/backend/internal/monitor"
	"github.com/ecakeman/alertflow/backend/internal/system"
	agentv1 "github.com/ecakeman/alertflow/gen/agent/v1"
	"github.com/redis/go-redis/v9"
	"google.golang.org/grpc"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	if len(os.Args) > 1 && (len(os.Args) != 2 || os.Args[1] != "migrate") {
		log.Error("usage: alertflow [migrate]")
		os.Exit(2)
	}
	databaseURL := env("ALERTFLOW_DATABASE_URL", db.DefaultDSN)
	conn, err := db.Open(databaseURL)
	if err != nil {
		log.Error("database", "err", err)
		os.Exit(1)
	}
	defer conn.Close()
	if len(os.Args) == 2 {
		log.Info("MySQL migrations applied")
		return
	}
	store := system.New(conn)
	var aside cache.Aside
	if redisURL := os.Getenv("ALERTFLOW_REDIS_URL"); redisURL != "" {
		opt, err := redis.ParseURL(redisURL)
		if err != nil {
			log.Error("redis", "err", err)
			os.Exit(1)
		}
		aside.Client = redis.NewClient(opt)
		aside.TTL = 5 * time.Second
	}
	root, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	k8sObserver, err := configureKubernetes(root, store, log)
	if err != nil {
		log.Error("kubernetes configuration", "err", err)
		os.Exit(1)
	}
	go monitor.Run(root, store, 4, log)
	go monitor.RunK8s(root, store, k8sObserver, log)
	go gateway.RunRecovery(root, store, 2*time.Second)
	if brokers := split(os.Getenv("ALERTFLOW_KAFKA_BROKERS")); len(brokers) > 0 && brokers[0] != "" {
		topic := env("ALERTFLOW_KAFKA_TOPIC", "alertflow.agent-task-ready.v1")
		go gateway.RunPublisher(root, store, brokers, topic, log)
		if target := os.Getenv("ALERTFLOW_AGENT_GRPC_TARGET"); target != "" {
			go gateway.RunConsumer(root, store, brokers, topic, "alertflow-agent-gateway", target, log)
		}
	}
	grpcServer := grpc.NewServer()
	agentv1.RegisterSystemGatewayServiceServer(grpcServer, &gateway.SystemServer{Store: store})
	lis, err := net.Listen("tcp", env("ALERTFLOW_GRPC_ADDR", ":9090"))
	if err != nil {
		log.Error("grpc listen", "err", err)
		os.Exit(1)
	}
	go func() {
		if err := grpcServer.Serve(lis); err != nil {
			log.Error("grpc", "err", err)
		}
	}()
	// 有界关闭：HTTP 与 gRPC 各自最多等待 shutdownTimeout，整体小于 45s terminationGracePeriod。
	const shutdownTimeout = 10 * time.Second
	var shutdownWG sync.WaitGroup
	shutdownWG.Add(2)
	go func() {
		defer shutdownWG.Done()
		<-root.Done()
		done := make(chan struct{})
		go func() {
			grpcServer.GracefulStop()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(shutdownTimeout):
			grpcServer.Stop()
		}
	}()
	var kubernetesTools http.Handler
	if token := os.Getenv("ALERTFLOW_K8S_MCP_TOKEN"); token != "" {
		client, namespace, clientErr := k8sObserver.KubernetesClient()
		if clientErr != nil {
			log.Warn("Kubernetes diagnostic tools unavailable", "err", clientErr)
		}
		kubernetesTools = k8stools.New(store, client, namespace, token)
	}
	httpServer := &http.Server{
		Addr:    env("ALERTFLOW_HTTP_ADDR", ":8080"),
		Handler: (&api.Server{Store: store, Cache: aside, Log: log, KubernetesTools: kubernetesTools, Artifacts: agentArtifacts(os.Getenv("ALERTFLOW_AGENT_GRPC_TARGET"))}).Handler(),
	}
	go func() {
		defer shutdownWG.Done()
		<-root.Done()
		ctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		_ = httpServer.Shutdown(ctx)
	}()
	log.Info("alertflow listening", "http", httpServer.Addr, "grpc", lis.Addr().String())
	if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Error("http", "err", err)
		os.Exit(1)
	}
	shutdownWG.Wait()
}

func env(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func split(raw string) []string {
	if raw == "" {
		return nil
	}
	return strings.Split(raw, ",")
}
