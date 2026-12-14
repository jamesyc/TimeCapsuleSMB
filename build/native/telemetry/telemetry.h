#ifndef TC_TELEMETRY_H
#define TC_TELEMETRY_H
#include "../common/platform.h"
#include <sys/stat.h>
#include <limits.h>
#define HEARTBEAT_AGENT_VERSION "5"
#ifndef HEARTBEAT_ENDPOINT
#define HEARTBEAT_ENDPOINT "http://timecapsulesmb.jamesyc.com/v1/router-heartbeats"
#endif
#define HEARTBEAT_TOKEN "8a3598c2b142dffda9513a4c41ff4dacb47abce9cd4e85cc0fd3260257c40c5d"
#define HEARTBEAT_MAX_FIELD 256
/* json_escape refuses a field longer than its buffer in payload.c, so those
 * buffers bound the payload before the delivery record and health: about
 * 5 KB of fields at their limits, ~0.4 KB of v2 fields and TC_MAX_LINKS
 * links of up to ~160 bytes with fully escaped names, at most
 * TC_PAYLOAD_BASE_MAX (test_largest_possible_heartbeat_still_fits). The
 * delivery record adds at most TC_DELIVERY_JSON_MAX and the health object
 * TC_HEALTH_JSON_MAX (test_payload.c, test_health.c); payload.c checks
 * that the three fit. An oversized payload sends no heartbeat; a health
 * object that does not fit goes as null. */
#define HEARTBEAT_MAX_JSON 16384
#define TC_PAYLOAD_BASE_MAX 9728
#define TC_DELIVERY_JSON_MAX 192
#ifndef HEARTBEAT_FLASH_CONFIG_PATH
#define HEARTBEAT_FLASH_CONFIG_PATH "/mnt/Flash/tcapsulesmb.conf"
#endif
#define HEARTBEAT_DEPLOY_RELEASE_TAG_KEY "TC_DEPLOY_RELEASE_TAG"


#ifndef TC_TELEMETRY_LANE
#define TC_TELEMETRY_LANE "6"
#endif
#define TC_INTERVAL_SECONDS 43200
/* The first retry of an undelivered heartbeat (usually DNS not ready yet
 * right after boot); planner.h has how later ones back off and their caps. */
#ifndef TC_HEARTBEAT_RETRY_SECONDS
#define TC_HEARTBEAT_RETRY_SECONDS 60
#endif
extern volatile sig_atomic_t telemetry_stop;
int telemetry_enabled(void);
/* How a heartbeat attempt ended, for the retry rules. One attempt that meets
 * several failures (building the payload, then the request) reports the
 * first in this order: delivered, cancelled, local_resource,
 * acp_unavailable, network, server. Within the request (telemetry_http), the
 * failures of the name lookup and of each address rank differently: server,
 * then local_resource, then network, since a server that answered at all
 * shows the network works. */
enum tc_outcome {
    TC_OUTCOME_DELIVERED, TC_OUTCOME_CANCELLED, TC_OUTCOME_LOCAL_RESOURCE,
    TC_OUTCOME_ACP_UNAVAILABLE, TC_OUTCOME_NETWORK, TC_OUTCOME_SERVER
};

struct tc_heartbeat_facts;
/* Which acp facts a heartbeat may keep instead of reading acp
 * (tc_heartbeat_facts_reusable): ones under max_age seconds old and, with
 * complete_only, from a complete collection. A zeroed one ({0, 0}) always
 * reads, as one-shot modes do; TC_FACTS_FOREVER keeps any it has. With
 * nothing collected yet a heartbeat reads whatever this says. The planner
 * picks one per attempt (planner.h's table). */
struct tc_facts_reuse { long max_age; int complete_only; };
#define TC_FACTS_FOREVER LONG_MAX
/* What building a payload found: failure is why it failed (cancelled,
 * acp_unavailable when there is no identity, server when it does not fit);
 * local_resource that an acp child could not start for want of resources
 * (the payload still went, with cached values). */
struct tc_payload_result { enum tc_outcome failure; int local_resource; };
/* Failed attempts since the last delivered heartbeat (planner.h), sent as
 * "delivery": how long and why a device could not report. since is a
 * monotonic time from this process, 0 for none. */
struct tc_delivery { unsigned failed; long since; unsigned local_resource, acp_unavailable, network, server; };
/* A heartbeat's id, kept from its first attempt until it is delivered, so
 * every retry of one heartbeat carries one id and the server keeps the
 * latest attempt (it may have stored an earlier one whose answer never
 * came back). Two states: none (id empty), or pending for one reason and
 * router ID. telemetry_payload builds an id when there is none or the
 * reason or router ID changed (a scheduled retry that became resource_high
 * is another heartbeat; the server ignores an id under another router);
 * the daemon clears it once a heartbeat is delivered. */
/* "hb1-" and 64 hex digits, and the NUL. */
#define TC_HEARTBEAT_ID_MAX 72
struct tc_heartbeat_ident {
    char id[TC_HEARTBEAT_ID_MAX];
    char reason[64];
    char router_id[HEARTBEAT_MAX_FIELD + 8];
};
static inline void tc_heartbeat_ident_clear(struct tc_heartbeat_ident *ident) { ident->id[0] = '\0'; }
/* What a payload is built from: the facts this process keeps, which of them
 * it may keep (struct tc_facts_reuse), the delivery record (NULL: none) and the
 * pending heartbeat id (NULL: a new id each time, as one-shot modes send,
 * unless report_token names the manager's report, whose id comes from the
 * token: the same in any daemon that sends it, whatever its reason). */
struct tc_health;
struct tc_payload_context {
    struct tc_heartbeat_facts *facts;
    struct tc_facts_reuse reuse;
    const struct tc_delivery *delivery;
    struct tc_heartbeat_ident *ident;
    const char *report_token; /* a handed report's token (NULL: none) */
    struct tc_health *health;  /* NULL: no health object */
    /* The attempt record: what this attempt's payload carried, the health
     * events among them (health.h), which the daemon marks reported once
     * the heartbeat is delivered. telemetry_payload clears it and fills it
     * in; the daemon clears it when it plans an attempt, so an attempt that
     * never builds a payload (cancelled first) carries nothing. */
    struct tc_payload_sent { int health; unsigned health_token; } sent;
};
int telemetry_payload(char *json, size_t cap, const char *reason, struct tc_payload_context *ctx,
                      struct tc_payload_result *result);
/* The whole request, name lookup included (http.c). */
#ifndef TC_HTTP_DEADLINE_MS
#define TC_HTTP_DEADLINE_MS 70000
#endif
/* The longest response head (status line, headers and blank line) http.c
 * reads; the body is never read. */
#define TC_HTTP_HEADER_MAX 4096
/* POST payload to url. 0 once the server answered with a 2xx head, or -1;
 * *outcome says which (http.c). */
int telemetry_http(const char *url, const char *payload, enum tc_outcome *outcome);
/* One heartbeat: payload and POST. Returns 0 when delivered, else 1, with
 * *outcome saying how it ended. */
int telemetry_cycle(const char *reason, struct tc_payload_context *ctx, enum tc_outcome *outcome);

#endif
