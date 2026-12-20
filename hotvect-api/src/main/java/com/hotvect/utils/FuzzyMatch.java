package com.hotvect.utils;

import java.util.Comparator;
import java.util.List;
import java.util.Set;
import java.util.stream.Collectors;

public class FuzzyMatch {
    private final Set<String> candidates;

    public FuzzyMatch(Set<String> candidates) {
        this.candidates = candidates;
    }

    public List<String> getClosestCandidates(String query) {
        return candidates.stream()
                .map(candidate -> new CandidateScore(candidate, similarityScore(query.toLowerCase(), candidate.toLowerCase())))
                .sorted(Comparator.comparingInt(CandidateScore::score).reversed())
                .limit(2)
                .map(CandidateScore::candidate)
                .collect(Collectors.toList());
    }

    private record CandidateScore(String candidate, int score) {}

    private static int similarityScore(String left, String right) {
        if (left.isEmpty() || right.isEmpty()) {
            return 0;
        }
        int commonLength = longestCommonSubsequenceLength(left, right);
        // Compute the fraction first to preserve rounding at half-percentage boundaries.
        double fraction = (2.0 * commonLength) / ((double) left.length() + right.length());
        return (int) Math.round(fraction * 100);
    }

    private static int longestCommonSubsequenceLength(String longer, String shorter) {
        if (shorter.length() > longer.length()) {
            return longestCommonSubsequenceLength(shorter, longer);
        }
        int start = 0;
        while (start < shorter.length() && longer.charAt(start) == shorter.charAt(start)) {
            start++;
        }
        int suffix = 0;
        while (suffix < shorter.length() - start
                && longer.charAt(longer.length() - 1 - suffix) == shorter.charAt(shorter.length() - 1 - suffix)) {
            suffix++;
        }
        int width = shorter.length() - start - suffix;
        if (width == 0) {
            return shorter.length();
        }

        // Each cell holds the LCS length for the corresponding shorter-string prefix.
        int[] lengths = new int[width + 1];
        for (int i = start; i < longer.length() - suffix; i++) {
            int diagonal = 0;
            for (int j = 1; j <= width; j++) {
                int above = lengths[j];
                if (longer.charAt(i) == shorter.charAt(start + j - 1)) {
                    lengths[j] = diagonal + 1;
                } else {
                    lengths[j] = Math.max(above, lengths[j - 1]);
                }
                diagonal = above;
            }
        }
        return start + lengths[width] + suffix;
    }
}
