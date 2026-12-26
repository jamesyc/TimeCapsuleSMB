#ifndef TC_STORAGE_RUNTIME_H
#define TC_STORAGE_RUNTIME_H
#include "../samba/runtime.h"

/* The payload folder at a volume's root, as deploy names it
 * (MANAGED_PAYLOAD_DIR_NAME). rsync's modules hide it (staging.c). */
#define TC_PAYLOAD_DIR ".samba4"

struct tc_storage_snapshot {
    struct tc_inventory inventory;
    struct tc_share_set shares;
    uint32_t available;
    /* Outcomes are indexed by this snapshot's inventory, never current dkN
     * order. A partial report is usable while its explicit failures retry. */
    uint32_t mounted, readonly, retry_prepare, retry_payload;
    /* The payload this pass looked for, and the volume it is on (-1: not
     * found). */
    struct tc_payload_name name;
    int payload_index;
    char payload[288];
};
/* 1 mounted as the expected HFS device, 0 unavailable, -1 probe failed. */
int tc_volume_mounted(const struct tc_volume *, int *writable);
/* An HFS data volume is mounted: 1, none: 0, the mount list unreadable: -1. */
int tc_storage_data_mounted(void);
int tc_storage_prepare(struct tc_storage_snapshot *, const struct tc_inventory *,
                       const struct tc_storage_snapshot *previous, const struct tc_runtime_config *,
                       int tune_ata, uint32_t requested);
/* Whether the payload is definitely nowhere: every volume listed that can hold
 * it was looked at and lacks the files. One that is not mounted, is read-only
 * or could not be inspected may yet hold them. */
int tc_storage_payload_absent(const struct tc_storage_snapshot *);
/* The volumes that were claimed and did not mount: only those that can hold
 * the payload when one is listed, else any. */
uint32_t tc_storage_unmounted(const struct tc_storage_snapshot *);
int tc_storage_refresh_needed(const struct tc_storage_snapshot *, const struct tc_inventory *);
int tc_storage_guard(const struct tc_volume *);
int tc_storage_guard_valid(const struct tc_volume *, int guard);
#endif
