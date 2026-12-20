package com.hotvect.onlineutils.hotdeploy.util;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.common.base.Charsets;
import com.google.common.io.CharStreams;
import com.google.common.reflect.ClassPath;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.utils.AlgorithmDefinitionReader;

import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.time.ZonedDateTime;
import java.util.HashSet;
import java.util.Optional;
import java.util.Set;
import java.util.regex.Pattern;

import static com.google.common.base.Preconditions.checkNotNull;
import static com.google.common.base.Preconditions.checkState;

public class AlgorithmUtils {
    private static final ObjectMapper OBJECT_MAPPER = new ObjectMapper();
    private AlgorithmUtils() {
    }

    public static AlgorithmDefinition readAlgorithmDefinitionFromClassLoader(String algorithmName, ClassLoader classLoader) throws MalformedAlgorithmException {
        return readAlgorithmDefinitionFromClassLoader(
                algorithmName,
                classLoader,
                new AlgorithmDefinitionReader());
    }

    /** Reads one definition using the caller's dependency-resolution policy. */
    public static AlgorithmDefinition readAlgorithmDefinitionFromClassLoader(
            String algorithmName,
            ClassLoader classLoader,
            AlgorithmDefinitionReader reader) throws MalformedAlgorithmException {

        String algorithmDefinitionJsonPattern = "^"+Pattern.quote(algorithmName)+"-algorithm-definition\\.json$";
        try (InputStream is = findFirstMatchingResourceAsStream(algorithmDefinitionJsonPattern, classLoader)) {
            String algoDefJson = CharStreams.toString(new InputStreamReader(is, Charsets.UTF_8));

            AlgorithmDefinition ret = java.util.Objects.requireNonNull(reader, "reader must not be null")
                    .parseCommitted(algoDefJson);
            checkState(algorithmName.equals(ret.algorithmId().algorithmName()),
                    "Read algorithm name %s does not match specified algorithm %s",
                    ret.algorithmId().algorithmName(), algorithmName);
            return ret;
        } catch (IOException e) {
            throw new MalformedAlgorithmException(e);
        }
    }

    private static InputStream findFirstMatchingResourceAsStream(String regex, ClassLoader classLoader) throws MalformedAlgorithmException {
        try {
            Pattern anyAlgoDefPattern = Pattern.compile(".*-algorithm-definition\\.json$");
            Set<String> algoDefsFoundForDebug = new HashSet<>();
            Pattern pattern = Pattern.compile(regex);
            ClassPath classPath = ClassPath.from(classLoader);

            for (ClassPath.ResourceInfo resourceInfo : classPath.getResources()) {
                String resourceName = resourceInfo.getResourceName();
                if (pattern.matcher(resourceName).matches()) {
                    InputStream is = classLoader.getResourceAsStream(resourceName);
                    return checkNotNull(is, resourceName + " is unexpectedly null");
                } else if (anyAlgoDefPattern.matcher(resourceName).matches()) {
                    algoDefsFoundForDebug.add(resourceName);
                }
            }
            throw new MalformedAlgorithmException("Cannot find resource matching " + regex + " in classpath. Available algorithm-definition files:" + algoDefsFoundForDebug);
        }catch (IOException e){
            throw new MalformedAlgorithmException(e);
        }
    }

    public static AlgorithmParameterMetadata readAlgorithmParameterMetadata(AlgorithmId algorithmId, File parameterFile, boolean strictAlgorithmVersionCheck) throws MalformedAlgorithmException {
        checkState(parameterFile != null, "Parameter source is required, but was not supplied");
        checkState(parameterFile.exists(), "Specified parameter source %s does not exist", parameterFile);
        try (AlgorithmParameterSource parameterSource = AlgorithmParameterSource.open(parameterFile);
             InputStream metadata = parameterSource.readMetadata(algorithmId)) {
            JsonNode parsed = new ObjectMapper().readTree(metadata);
            if (parsed.has("artifact_type") && !"snapshot".equals(parsed.get("artifact_type").textValue())) {
                throw new IllegalArgumentException("Complete parameter loading requires a snapshot, not "
                        + parsed.get("artifact_type") + ": " + parameterFile);
            }
            AlgorithmId algorithmIdFromZip = new AlgorithmId(
                    checkNotNull(parsed.get("algorithm_name").asText(), "algorithm_name not found"),
                    checkNotNull(parsed.get("algorithm_version").asText(), "algorithm_version not found")
            );
            String parameterId = checkNotNull(parsed.get("parameter_id").asText(), "parameter_id not found");
            var trainingCutoffTime = Optional.ofNullable(parsed.get("training_cutoff_time"))
                    .map(JsonNode::asText)
                    .map(value -> ZonedDateTime.parse(value).toInstant());
            if (trainingCutoffTime.isEmpty()) {
                // Released v11 archives retain their IDs and may record a date-only anchor.
                trainingCutoffTime = Optional.ofNullable(parsed.get("last_test_time"))
                        .map(JsonNode::asText)
                        .map(value -> value.length() == 10
                                ? LocalDate.parse(value).atStartOfDay(ZoneOffset.UTC).toInstant()
                                : ZonedDateTime.parse(value).toInstant());
            }
            var ret = new AlgorithmParameterMetadata(
                    algorithmIdFromZip,
                    parameterId,
                    checkNotNull(ZonedDateTime.parse(parsed.get("ran_at").asText()).toInstant(), "ran_at not found"),
                    trainingCutoffTime
            );
            if (strictAlgorithmVersionCheck){
                checkState(
                        algorithmIdFromZip.equals(algorithmId),
                        "AlgorithmID read from algorithm-parameters.json does not match. Specified:%s read:%s",
                        algorithmId,
                        algorithmIdFromZip
                );
            }
            return ret;
        } catch (IOException e) {
            throw new MalformedAlgorithmException(e);
        }
    }

}
