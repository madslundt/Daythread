package com.daythread.app.core;

import java.util.HashMap;
import java.util.Map;

/** An offline archive delays its own ordered audio and dependent actions.
 * A rejected generation request delays only that job, so capture keeps uploading.
 */
public final class UploadRetries {
    private final Map<Destination, RetryBackoff> destinations = new HashMap<>();
    private final Map<String, RetryBackoff> actions = new HashMap<>();

    public synchronized boolean ready(Outbox.Item item, long now) {
        RetryBackoff destination = destinations.get(item.destination());
        RetryBackoff action = actions.get(item.id());
        return (destination == null || destination.ready(now)) && (action == null || action.ready(now));
    }
    public synchronized void failed(Outbox.Item item, long now) {
        RetryBackoff retry = item.kind().equals("generation")
            ? actions.computeIfAbsent(item.id(), ignored -> new RetryBackoff(30000, 15 * 60 * 1000))
            : destinations.computeIfAbsent(item.destination(), ignored -> new RetryBackoff(30000, 15 * 60 * 1000));
        retry.fail(now);
    }
    public synchronized void uploaded(Outbox.Item item) {
        actions.remove(item.id());
        destinations.remove(item.destination());
    }
    public synchronized void reset() {
        destinations.clear();
        actions.clear();
    }
}
