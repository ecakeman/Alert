package com.alertflow.integration.mcp;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.Test;

class KubernetesMcpGatewayTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    @Test
    void forwardsProviderTokenAndStructuredArgumentsWithoutLosingToolErrors() throws Exception {
        try (Upstream upstream = new Upstream()) {
            AtomicLong clock = new AtomicLong();
            McpClientManager clients = clients(upstream, clock);
            McpGateway gateway = gateway(clients, true);
            JsonNode listed = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/list", JSON.createObjectNode())));
            assertEquals(4, listed.path("result").path("tools").size());
            assertFalse(listed.toString().contains("delete_pod"));
            assertTrue(listed.toString().contains("inputSchema"));

            ObjectNode arguments = JSON.createObjectNode();
            arguments.put("target_id", "target-1");
            arguments.put("pod_name", "orders-abc");
            arguments.put("container", "quoted\"container\nline");
            arguments.putObject("_context").put("task_id", "task-1").put("episode_id", "episode-1")
                    .put("execution_generation", 2).put("input_version", 3);
            ObjectNode params = JSON.createObjectNode();
            params.put("name", "kubernetes.get_logs");
            params.set("arguments", arguments);
            upstream.toolResult.set(JSON.readTree("""
                    {"content":[{"type":"text","text":"日志接口暂不可用"},{"type":"text","text":"请检查容器状态"}],
                     "structuredContent":{"code":"LOG_UNAVAILABLE"},"isError":true}
                    """));
            JsonNode response = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/call", params)));

            assertEquals("Bearer upstream-token", upstream.authorization.get());
            assertEquals("get_logs", upstream.call.get().path("params").path("name").asText());
            assertEquals(arguments, upstream.call.get().path("params").path("arguments"));
            assertEquals(upstream.toolResult.get(), response.path("result"));
            assertTrue(response.path("result").path("isError").asBoolean());
            assertEquals(2, response.path("result").path("content").size());
            assertEquals(37, response.path("id").asInt());
        }
    }

    @Test
    void failedInitialCatalogRecoversAndRepeatedListingsAreThrottled() throws Exception {
        try (Upstream upstream = new Upstream()) {
            AtomicLong clock = new AtomicLong();
            upstream.catalogAvailable.set(false);
            McpClientManager clients = clients(upstream, clock);
            assertEquals(1, upstream.listRequests.get());
            for (int i = 0; i < 10; i++) {
                assertTrue(clients.tools().isEmpty());
            }
            assertEquals(1, upstream.listRequests.get());

            upstream.catalogAvailable.set(true);
            clock.addAndGet(Duration.ofSeconds(5).toNanos());
            assertEquals(5, clients.tools().size());
            assertEquals(2, upstream.listRequests.get());
            clients.tools();
            assertEquals(2, upstream.listRequests.get());
        }
    }

    @Test
    void unsuccessfulHttpAndJsonRpcResponsesCannotBecomeSuccessfulToolResults() throws Exception {
        try (Upstream upstream = new Upstream()) {
            McpGateway gateway = gateway(clients(upstream, new AtomicLong()), true);
            ObjectNode params = JSON.createObjectNode().put("name", "kubernetes.get_workloads");
            params.putObject("arguments");
            upstream.callStatus.set(503);
            JsonNode failedHttp = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/call", params)));
            assertEquals(-32002, failedHttp.path("error").path("code").asInt());
            assertFalse(failedHttp.has("result"));

            upstream.callStatus.set(200);
            upstream.rpcError.set(true);
            JsonNode failedRpc = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/call", params)));
            assertEquals(-32002, failedRpc.path("error").path("code").asInt());
            assertFalse(failedRpc.has("result"));
        }
    }

    @Test
    void kubernetesDefaultsGrantOnlyFourReadToolsToTheMainAgent() throws Exception {
        McpPolicy disabled = McpPolicy.memory();
        McpPolicy enabled = McpPolicy.memory("upstream-token");
        for (String tool : Set.of("get_workloads", "list_pods", "get_events", "get_logs")) {
            assertFalse(disabled.allowed("alertflow-main-agent", "kubernetes", tool));
            assertTrue(enabled.allowed("alertflow-main-agent", "kubernetes", tool));
            assertFalse(enabled.allowed("knowledge-agent", "kubernetes", tool));
        }
        assertFalse(enabled.allowed("alertflow-main-agent", "kubernetes", "delete_pod"));
        assertFalse(enabled.allowed("alertflow-main-agent", "other", "get_logs"));

        try (Upstream upstream = new Upstream()) {
            McpGateway gateway = gateway(clients(upstream, new AtomicLong()), true);
            JsonNode listed = JSON.readTree(gateway.dispatch("Bearer knowledge-token", rpc("tools/list", JSON.createObjectNode())));
            assertTrue(listed.path("result").path("tools").isEmpty());
            ObjectNode params = JSON.createObjectNode().put("name", "kubernetes.get_logs");
            params.putObject("arguments");
            JsonNode denied = JSON.readTree(gateway.dispatch("Bearer knowledge-token", rpc("tools/call", params)));
            assertEquals(-32001, denied.path("error").path("code").asInt());
            assertEquals(0, upstream.callRequests.get());
        }
    }

    @Test
    void rejectsNonObjectArgumentsBeforeContactingTheProvider() throws Exception {
        try (Upstream upstream = new Upstream()) {
            McpGateway gateway = gateway(clients(upstream, new AtomicLong()), true);
            ObjectNode params = JSON.createObjectNode().put("name", "kubernetes.get_logs");
            params.putArray("arguments").add("not an object");
            JsonNode response = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/call", params)));
            assertEquals(-32602, response.path("error").path("code").asInt());
            assertEquals(0, upstream.callRequests.get());
        }
    }

    @Test
    void keepsOtherProvidersUsableWithoutKubernetesCredentials() throws Exception {
        try (Upstream upstream = new Upstream()) {
            upstream.requireToken.set(false);
            McpClientManager clients = new McpClientManager(Map.of("other", upstream.endpoint()), Map.of(),
                    Duration.ofSeconds(5), System::nanoTime);
            McpPolicy policy = McpPolicy.memory();
            policy.remember("main-token", "alertflow-main-agent");
            policy.grant("alertflow-main-agent", "other", "get_workloads");
            McpGateway gateway = new McpGateway(policy, clients);
            ObjectNode params = JSON.createObjectNode().put("name", "other.get_workloads");
            params.putObject("arguments").put("episode_id", "episode-1");
            JsonNode response = JSON.readTree(gateway.dispatch("Bearer main-token", rpc("tools/call", params)));
            assertFalse(response.path("result").path("isError").asBoolean());
            assertEquals("provider evidence", response.path("result").path("content").get(0).path("text").asText());
            assertEquals("episode-1", upstream.call.get().path("params").path("arguments").path("episode_id").asText());
        }
    }

    private static McpClientManager clients(Upstream upstream, AtomicLong clock) {
        return new McpClientManager(Map.of("kubernetes", upstream.endpoint()), Map.of("kubernetes", "upstream-token"),
                Duration.ofSeconds(5), clock::get);
    }

    private static McpGateway gateway(McpClientManager clients, boolean enabled) {
        McpPolicy policy = enabled ? McpPolicy.memory("upstream-token") : McpPolicy.memory();
        policy.remember("main-token", "alertflow-main-agent");
        policy.remember("knowledge-token", "knowledge-agent");
        return new McpGateway(policy, clients);
    }

    private static String rpc(String method, JsonNode params) throws IOException {
        ObjectNode request = JSON.createObjectNode().put("jsonrpc", "2.0").put("id", 37).put("method", method);
        request.set("params", params);
        return JSON.writeValueAsString(request);
    }

    private static final class Upstream implements AutoCloseable {
        final HttpServer server;
        final AtomicBoolean catalogAvailable = new AtomicBoolean(true);
        final AtomicBoolean requireToken = new AtomicBoolean(true);
        final AtomicBoolean rpcError = new AtomicBoolean(false);
        final AtomicInteger callStatus = new AtomicInteger(200);
        final AtomicInteger listRequests = new AtomicInteger();
        final AtomicInteger callRequests = new AtomicInteger();
        final AtomicReference<String> authorization = new AtomicReference<>();
        final AtomicReference<JsonNode> call = new AtomicReference<>();
        final AtomicReference<JsonNode> toolResult = new AtomicReference<>();

        Upstream() throws IOException {
            server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            toolResult.set(JSON.readTree("""
                    {"content":[{"type":"text","text":"provider evidence"}],"isError":false}
                    """));
            server.createContext("/internal/mcp/kubernetes", this::handle);
            server.start();
        }

        String endpoint() {
            return "http://127.0.0.1:" + server.getAddress().getPort() + "/internal/mcp/kubernetes";
        }

        void handle(HttpExchange exchange) throws IOException {
            authorization.set(exchange.getRequestHeaders().getFirst("Authorization"));
            if (requireToken.get() && !"Bearer upstream-token".equals(authorization.get())) {
                reply(exchange, 401, "{\"error\":\"unauthorized\"}");
                return;
            }
            JsonNode request = JSON.readTree(exchange.getRequestBody());
            if ("tools/list".equals(request.path("method").asText())) {
                listRequests.incrementAndGet();
                if (!catalogAvailable.get()) {
                    reply(exchange, 503, "{\"error\":\"not ready\"}");
                    return;
                }
                ObjectNode response = JSON.createObjectNode().put("jsonrpc", "2.0").put("id", 1);
                var tools = response.putObject("result").putArray("tools");
                for (String name : Set.of("get_workloads", "list_pods", "get_events", "get_logs", "delete_pod")) {
                    ObjectNode tool = tools.addObject().put("name", name).put("description", "test " + name);
                    tool.putObject("inputSchema").put("type", "object").putObject("properties");
                }
                reply(exchange, 200, response.toString());
                return;
            }
            callRequests.incrementAndGet();
            call.set(request);
            ObjectNode response = JSON.createObjectNode().put("jsonrpc", "2.0").put("id", 1);
            if (rpcError.get()) {
                response.putObject("error").put("code", -32602).put("message", "invalid tool request");
            } else {
                response.set("result", toolResult.get());
            }
            reply(exchange, callStatus.get(), response.toString());
        }

        private void reply(HttpExchange exchange, int status, String body) throws IOException {
            byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(status, bytes.length);
            exchange.getResponseBody().write(bytes);
            exchange.close();
        }

        @Override
        public void close() {
            server.stop(0);
        }
    }
}
