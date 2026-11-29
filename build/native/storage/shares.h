#ifndef TC_STORAGE_SHARES_H
#define TC_STORAGE_SHARES_H
#include "mast.h"
#define TC_SHARE_NAME_MAX 256
struct tc_share {
    char name[TC_SHARE_NAME_MAX], path[288], device[16], uuid[37];
    /* whole_volume: path is the volume's root, which holds the payload
     * folder; otherwise it is a folder below the root (ShareRoot). */
    int builtin, whole_volume;
};
struct tc_share_set {
    struct tc_share values[TC_MAX_VOLUMES];
    size_t count;
};

/* The folder a volume's share serves: an internal disk's ShareRoot unless the
 * disk-root option (internal_root) is on, any other volume's root. -1 when it
 * does not fit in size. Samba's share and rsync's module both serve it. */
int tc_share_path(char *out, size_t size, const struct tc_volume *, int internal_root);
/* Availability is a live mount/writability observation supplied by the
 * manager. Projection itself never touches a disk or creates ShareRoot. */
int tc_shares_build(struct tc_share_set *, const struct tc_inventory *, uint32_t available, int internal_root,
                    int advertise_afp);
int tc_shares_equal(const struct tc_share_set *, const struct tc_share_set *);
/* The smb.conf section for a share name (a tc_share name, shorter than
 * TC_SHARE_NAME_MAX): the name a Mac asks for. */
void tc_share_section(char out[TC_SHARE_NAME_MAX], const char *name);
#endif
