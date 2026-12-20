package com.hotvect.onlineutils.hotdeploy.util;

import java.time.Instant;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.time.format.ResolverStyle;
import java.util.regex.Pattern;

/** Identity convention for v12 parameter archives, independent of snapshot or patch kind. */
public final class ParameterIds {
    private static final Pattern ID = Pattern.compile(
            "training_cutoff_time_([0-9]{8}T[0-9]{6}Z)-[A-Za-z0-9._-]+");
    private static final DateTimeFormatter TIME = DateTimeFormatter.ofPattern("uuuuMMdd'T'HHmmss'Z'")
            .withResolverStyle(ResolverStyle.STRICT);

    private ParameterIds() { }

    public static Instant cutoff(String parameterId) {
        var match = ID.matcher(parameterId);
        if (!match.matches()) {
            throw new IllegalArgumentException(
                    "Parameter ID must use training_cutoff_time_<YYYYMMDDTHHMMSSZ>-<run suffix>: " + parameterId);
        }
        return LocalDateTime.parse(match.group(1), TIME).toInstant(ZoneOffset.UTC);
    }
}
