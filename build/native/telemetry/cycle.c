#include "telemetry.h"

int telemetry_cycle(const char *reason, struct tc_payload_context *ctx, enum tc_outcome *outcome) {
    char payload[HEARTBEAT_MAX_JSON];
    enum tc_outcome posted;
    struct tc_payload_result built;
    if (telemetry_payload(payload, sizeof(payload), reason, ctx, &built)) {
        *outcome = built.failure;
    } else if (telemetry_stop) {
        *outcome = TC_OUTCOME_CANCELLED;
    } else if (!telemetry_enabled()) {
        /* Turned off while the payload was built (an acp collection can
         * take a minute): the last moment before anything leaves the
         * device. The daemon then exits at its next check, and --once
         * sends nothing. */
        fputs("telemetry: turned off; heartbeat not sent\n", stderr);
        *outcome = TC_OUTCOME_CANCELLED;
    } else if (telemetry_http(HEARTBEAT_ENDPOINT, payload, &posted)) {
        *outcome = posted;
        fputs("telemetry: POST failed\n", stderr);
    } else {
        *outcome = TC_OUTCOME_DELIVERED;
    }
    /* A child that could not start ranks above the failure it led to. */
    if (built.local_resource && *outcome > TC_OUTCOME_LOCAL_RESOURCE) *outcome = TC_OUTCOME_LOCAL_RESOURCE;
    return *outcome == TC_OUTCOME_DELIVERED ? 0 : 1;
}
