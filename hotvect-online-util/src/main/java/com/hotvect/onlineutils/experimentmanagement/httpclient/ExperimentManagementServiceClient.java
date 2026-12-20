package com.hotvect.onlineutils.experimentmanagement.httpclient;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.fasterxml.jackson.datatype.jsr310.JavaTimeModule;
import com.google.common.net.HttpHeaders;
import com.hotvect.onlineutils.experimentmanagement.generated.GetDefaultVariantAndActiveExperimentsOperation;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfo;
import com.hotvect.onlineutils.experimentmanagement.generated.GetAlgorithmOperation;
import com.hotvect.onlineutils.experimentmanagement.generated.GetLatestAlgorithmParameterOperation;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.experimentmanagement.generated.GetAlgorithmParameterOperation;
import com.hotvect.onlineutils.experimentmanagement.generated.GetLatestSnapshotOperation;
import com.hotvect.onlineutils.experimentmanagement.generated.GetParameterRevisionsOperation;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.SlotNotFoundException;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Objects;
import java.util.function.Supplier;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * HTTP client for the existing EMS read API.
 * <p>
 * The base URI is the EMS service root. Unscoped slots use the global slot API.
 * An explicit project scopes both the root and its dependency slot reads.
 */
public class ExperimentManagementServiceClient implements ExperimentManagementStateSource {
    private static final Logger LOG = LoggerFactory.getLogger(ExperimentManagementServiceClient.class);
    private static final ObjectMapper OBJECT_MAPPER = new ObjectMapper()
            .registerModule(new JavaTimeModule());

    private final HttpClient client;
    private final Supplier<String> tokenSupplier;
    private final URI emsBaseUri;
    private final Duration readTimeout;

    public ExperimentManagementServiceClient(
            final URI emsBaseUri,
            final Duration connectTimeout,
            final Duration readTimeout,
            final Supplier<String> tokenSupplier) {
        this(
                emsBaseUri,
                readTimeout,
                tokenSupplier,
                HttpClient.newBuilder()
                        .connectTimeout(Objects.requireNonNull(connectTimeout, "connectTimeout must not be null"))
                        .build()
        );
    }

    ExperimentManagementServiceClient(
            final URI emsBaseUri,
            final Duration readTimeout,
            final Supplier<String> tokenSupplier,
            final HttpClient client) {
        this.emsBaseUri = Objects.requireNonNull(emsBaseUri, "emsBaseUri must not be null");
        this.readTimeout = Objects.requireNonNull(readTimeout, "readTimeout must not be null");
        this.tokenSupplier = Objects.requireNonNull(tokenSupplier, "tokenSupplier must not be null");
        this.client = Objects.requireNonNull(client, "client must not be null");
    }

    /**
     * Fetches the current default variant and active experiments payload for one slot.
     */
    @Override
    public Slot getDefaultVariantAndActiveExperiments(final String slotName) throws IOException, InterruptedException {
        final Slot slot = EmsSlotStateMapper.toSlot(getDefaultVariantAndActiveExperimentsDocument(slotName));
        LOG.info(
                "Fetched EMS state for slot {}: totalNumberOfShards={}, experiments={}, userForcedAssignments={}",
                slotName,
                slot.totalNumberOfShards(),
                slot.experiments().size(),
                slot.userForcedAssignments().size());
        return slot;
    }

    @Override
    public Slot getDefaultVariantAndActiveExperiments(final String project, final String slotName)
            throws IOException, InterruptedException {
        if (project == null) {
            return getDefaultVariantAndActiveExperiments(slotName);
        }
        final Slot slot = EmsSlotStateMapper.toSlot(getDefaultVariantAndActiveExperimentsDocument(project, slotName));
        LOG.info(
                "Fetched EMS state for slot {}/{}: totalNumberOfShards={}, experiments={}, userForcedAssignments={}",
                project,
                slotName,
                slot.totalNumberOfShards(),
                slot.experiments().size(),
                slot.userForcedAssignments().size());
        return slot;
    }

    /** Fetches the known active-slot fields for archival in an offline snapshot. */
    public SlotActiveInfo getDefaultVariantAndActiveExperimentsDocument(final String slotName)
            throws IOException, InterruptedException {
        return getDefaultVariantAndActiveExperimentsDocument(null, slotName);
    }

    /** Fetches active-slot fields for one slot in an optional EMS project. */
    public SlotActiveInfo getDefaultVariantAndActiveExperimentsDocument(final String project, final String slotName)
            throws IOException, InterruptedException {
        final URI uri = project == null
                ? GetDefaultVariantAndActiveExperimentsOperation.resolve(emsBaseUri, slotName)
                : resolveProjectSlotActiveUri(emsBaseUri, project, slotName);
        final HttpResponse<String> response =
                client.send(
                        buildRequest(uri),
                        HttpResponse.BodyHandlers.ofString());
        if (response.statusCode() == 404) {
            throw new SlotNotFoundException(project == null ? slotName : project + "/" + slotName, response.body());
        }
        requireSuccess(response);
        return decodeSlotStateDocument(response.body());
    }

    private static URI resolveProjectSlotActiveUri(final URI baseUri, final String project, final String slotName) {
        String normalizedBase = Objects.requireNonNull(baseUri, "baseUri must not be null").toString();
        if (!normalizedBase.endsWith("/")) {
            normalizedBase += "/";
        }
        String encodedProject = URLEncoder.encode(Objects.requireNonNull(project, "project must not be null"), StandardCharsets.UTF_8)
                .replace("+", "%20");
        String encodedSlot = URLEncoder.encode(Objects.requireNonNull(slotName, "slotName must not be null"), StandardCharsets.UTF_8)
                .replace("+", "%20");
        return URI.create(normalizedBase + "projects/" + encodedProject + "/slots/" + encodedSlot
                + "/defaultVariantAndActiveExperiments");
    }

    /** Base URI recorded as the source of an exported EMS state snapshot. */
    public URI baseUri() {
        return emsBaseUri;
    }

    @Override
    public AlgorithmWithRevisions getAlgorithm(AlgorithmId id) throws IOException, InterruptedException {
        var algorithmResponse = client.send(buildRequest(GetAlgorithmOperation.resolve(
                emsBaseUri, id.algorithmName(), id.algorithmVersion())), HttpResponse.BodyHandlers.ofString());
        requireSuccess(algorithmResponse);
        var algorithm = OBJECT_MAPPER.readValue(algorithmResponse.body(), GetAlgorithmOperation.RESPONSE_TYPE);
        if (!id.algorithmName().equals(algorithm.algorithmName())
                || !id.algorithmVersion().equals(algorithm.algorithmVersion())) {
            throw new IllegalArgumentException("EMS returned a different algorithm for " + id);
        }
        if ("NONE".equals(algorithm.parameterMode())) {
            return new AlgorithmWithRevisions(new AlgorithmMetadata(id.algorithmName(), id.algorithmVersion(), null,
                    algorithm.absoluteS3JarPath(), null), List.of());
        }
        if (!"REQUIRED".equals(algorithm.parameterMode())) {
            throw new IllegalArgumentException("Unknown EMS parameter mode for " + id);
        }
        var parameter = readParameter(GetLatestAlgorithmParameterOperation.resolve(emsBaseUri,
                id.algorithmName(), id.algorithmVersion()), GetLatestAlgorithmParameterOperation.RESPONSE_TYPE);
        if (!id.algorithmName().equals(parameter.algorithm().algorithmName())
                || !id.algorithmVersion().equals(parameter.algorithm().algorithmVersion())) {
            throw new IllegalArgumentException("EMS returned parameters for a different algorithm than " + id);
        }
        var revisions = new ArrayList<ParameterRevision>();
        revisions.addAll(parameter.parameterRevisions().stream().map(ParameterRevision::from).toList());
        revisions.add(ParameterRevision.from(parameter));
        var metadata = new AlgorithmMetadata(id.algorithmName(), id.algorithmVersion(), parameter.algorithmParameterId(),
                parameter.algorithm().absoluteS3JarPath(), parameter.absoluteS3Path());
        return new AlgorithmWithRevisions(metadata, revisions);
    }

    @Override
    public ParameterRevision getParameterRevision(String parameterId) throws IOException, InterruptedException {
        return ParameterRevision.from(readParameter(GetAlgorithmParameterOperation.resolve(emsBaseUri, parameterId),
                GetAlgorithmParameterOperation.RESPONSE_TYPE));
    }

    private <T> T readParameter(URI uri, Class<T> type) throws IOException, InterruptedException {
        ObjectNode parameter = read(uri, ObjectNode.class);
        if (parameter == null || !parameter.hasNonNull("training_cutoff_time")) {
            throw new IOException("EMS parameter read requires training_cutoff_time");
        }
        // Before the revision catalogue, every registration was a standalone snapshot.
        // EMS uses the same interpretation when it migrates these registrations.
        if (!parameter.has("artifact_type") && !parameter.has("base_training_cutoff_time")
                && !parameter.has("parameter_revisions")) {
            parameter.put("artifact_type", "snapshot");
            parameter.putArray("parameter_revisions");
        }
        if (!parameter.hasNonNull("artifact_type")) {
            throw new IOException("EMS parameter read requires artifact_type for revision metadata");
        }
        return OBJECT_MAPPER.treeToValue(parameter, type);
    }

    @Override
    public ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) throws IOException, InterruptedException {
        var uri = GetLatestSnapshotOperation.resolve(emsBaseUri,
                id.algorithmName(), id.algorithmVersion(), through.toString());
        var response = client.send(buildRequest(uri), HttpResponse.BodyHandlers.ofString());
        if (response.statusCode() == 204) return null;
        requireSuccess(response);
        return ParameterRevision.from(OBJECT_MAPPER.readValue(response.body(), GetLatestSnapshotOperation.RESPONSE_TYPE));
    }

    @Override
    public List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through)
            throws IOException, InterruptedException {
        return read(GetParameterRevisionsOperation.resolve(emsBaseUri, id.algorithmName(), id.algorithmVersion(),
                from.toString(), through.toString()), GetParameterRevisionsOperation.RESPONSE_TYPE)
                .algorithmParameters().stream().map(ParameterRevision::from).toList();
    }

    private <T> T read(URI uri, Class<T> type) throws IOException, InterruptedException {
        var response = client.send(buildRequest(uri), HttpResponse.BodyHandlers.ofString());
        requireSuccess(response);
        return OBJECT_MAPPER.readValue(response.body(), type);
    }

    private HttpRequest buildRequest(final URI uri) {
        final HttpRequest.Builder builder = HttpRequest.newBuilder()
                .method(
                        GetDefaultVariantAndActiveExperimentsOperation.HTTP_METHOD,
                        HttpRequest.BodyPublishers.noBody())
                .uri(uri)
                .timeout(readTimeout)
                .header("Accept", "application/json");
        final String token = tokenSupplier.get();
        if (token != null && !token.isBlank()) {
            builder.header(HttpHeaders.AUTHORIZATION, "Bearer " + token);
        }
        return builder.build();
    }

    private static void requireSuccess(final HttpResponse<String> response) {
        if (response.statusCode() != 200) {
            throw new RuntimeException("Call to EMS failed with error message: " + response.body());
        }
    }

    static Slot decodeSlotState(final String payload) throws IOException {
        return EmsSlotStateMapper.toSlot(decodeSlotStateDocument(payload));
    }

    static SlotActiveInfo decodeSlotStateDocument(final String payload) throws IOException {
        return OBJECT_MAPPER.readValue(payload, GetDefaultVariantAndActiveExperimentsOperation.RESPONSE_TYPE);
    }

    @Override
    public void close() {
        client.close();
    }
}
