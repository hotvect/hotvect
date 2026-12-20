package com.hotvect.offlineutils.commandline;

import com.google.common.util.concurrent.MoreExecutors;
import com.google.common.util.concurrent.ThreadFactoryBuilder;
import com.hotvect.utils.VerboseCallable;
import com.hotvect.utils.VerboseRunnable;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.lang.management.ManagementFactory;
import java.lang.management.MemoryMXBean;
import java.util.Map;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

public abstract class Task extends VerboseCallable<Map<String, Object>> {
    protected final Logger LOGGER = LoggerFactory.getLogger(this.getClass());
    protected final OfflineTaskContext offlineTaskContext;

    protected Task(OfflineTaskContext offlineTaskContext) {
        this.offlineTaskContext = offlineTaskContext;
    }


    protected abstract Map<String, Object> perform() throws Exception;

    protected Integer resolveReadQueueSize() {
        return resolveQueueSize(offlineTaskContext.options().readQueueLength);
    }

    protected Integer resolveWriteQueueSize() {
        return resolveQueueSize(offlineTaskContext.options().writeQueueLength);
    }

    private Integer resolveQueueSize(int splitQueueLength) {
        if (splitQueueLength > 0) {
            return splitQueueLength;
        }
        return offlineTaskContext.options().queueLength > 0 ? offlineTaskContext.options().queueLength : null;
    }

    protected boolean resolveOrderedOutput(boolean algorithmDefault, String taskName) {
        if (offlineTaskContext.options().ordered && offlineTaskContext.options().unordered) {
            throw new IllegalArgumentException("At most one of ordered or unordered " + taskName + " modes may be enabled.");
        }
        if (offlineTaskContext.options().ordered) {
            return true;
        }
        if (offlineTaskContext.options().unordered) {
            return false;
        }
        return algorithmDefault;
    }

    @Override
    protected Map<String, Object> doCall() throws Exception {
        boolean mappingsMode = !offlineTaskContext.options().sourceDestMappings.isEmpty();
        if (!mappingsMode) {
            LOGGER.info(
                    "Running {}: channels={}, source_paths={}, destination={}",
                    this.getClass().getSimpleName(),
                    offlineTaskContext.options().sourceFiles.size(),
                    offlineTaskContext.options().sourceFiles.values().stream().mapToInt(java.util.List::size).sum(),
                    offlineTaskContext.options().destinationFile
            );
        } else {
            LOGGER.info(
                    "Running {} with {} source/destination mapping(s)",
                    this.getClass().getSimpleName(),
                    offlineTaskContext.options().sourceDestMappings.size()
            );
        }

        LOGGER.debug("Task sources: {}", offlineTaskContext.options().sourceFiles);

        MemoryMXBean memBean = ManagementFactory.getMemoryMXBean();
        AtomicLong maxMemoryUsage = new AtomicLong();

        ScheduledExecutorService memoryUsageReporter = exitingScheduledExecutor();
        Runnable reportMemoryUsage = new VerboseRunnable() {
            @Override
            protected void doRun() throws Exception {
                // Sampled JVM heap + nonheap bytes, not process RSS.
                final long totalMemoryUsage = memBean.getHeapMemoryUsage().getUsed() + memBean.getNonHeapMemoryUsage().getUsed();
                maxMemoryUsage.getAndUpdate(previous -> Math.max(totalMemoryUsage, previous));
            }
        };
        reportMemoryUsage.run();
        memoryUsageReporter.scheduleAtFixedRate(reportMemoryUsage, 2, 2, TimeUnit.SECONDS);
        try {

            Map<String, Object> metadata = perform();
            reportMemoryUsage.run();
            metadata.put("execution_defaults_algorithm", offlineTaskContext.options().executionDefaultsAlgorithm);
            metadata.put("task_type", this.getClass().getSimpleName());
            metadata.put("metadata_location", offlineTaskContext.options().metadataLocation.toString());
            if(offlineTaskContext.options().destinationFile != null){
                metadata.put("destination_file", offlineTaskContext.options().destinationFile.toString());
            }
            if (!mappingsMode) {
                metadata.put("source_file", offlineTaskContext.options().sourceFiles.toString());
            }
            metadata.putAll(offlineTaskContext.sourceMetadata());
            metadata.put("max_memory_usage", maxMemoryUsage.get());
            return metadata;
        } finally {
            memoryUsageReporter.shutdown();
        }
    }

    private ScheduledExecutorService exitingScheduledExecutor() {
        return MoreExecutors.getExitingScheduledExecutorService(
                new ScheduledThreadPoolExecutor(1, new ThreadFactoryBuilder().setNameFormat("memory-reporter").build())
        );
    }



}
