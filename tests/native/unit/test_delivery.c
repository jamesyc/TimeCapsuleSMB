/* delivery.h's table for both ways. */
#include "service/delivery.h"
#include <assert.h>

#define RELOADS TC_DELIVERY_RELOADS
#define REREADS TC_DELIVERY_REREADS

/* A program that does not run takes every version when it starts. */
static void not_running(void) {
    struct tc_delivery d = {0, 0};
    assert(tc_delivery_published(&d, RELOADS, 0, 0, 0) == TC_DELIVERY_NONE);
    assert(tc_delivery_published(&d, RELOADS, 1, 0, 0) == TC_DELIVERY_NONE);
    assert(tc_delivery_pending(&d));
    tc_delivery_started(&d);
    assert(!tc_delivery_pending(&d) && tc_delivery_answering(&d, RELOADS) == TC_DELIVERY_NONE);
}

/* smbd: a reload once it answers, and only one for several publishes; a new
 * binary restarts it. */
static void reloads(void) {
    struct tc_delivery d = {0, 0};
    tc_delivery_started(&d);
    assert(tc_delivery_published(&d, RELOADS, 0, 1, 1) == TC_DELIVERY_RELOAD && !tc_delivery_pending(&d));
    assert(tc_delivery_published(&d, RELOADS, 0, 1, 0) == TC_DELIVERY_NONE); /* still starting: held */
    assert(tc_delivery_published(&d, RELOADS, 0, 1, 0) == TC_DELIVERY_NONE);
    assert(tc_delivery_answering(&d, RELOADS) == TC_DELIVERY_RELOAD);
    assert(tc_delivery_answering(&d, RELOADS) == TC_DELIVERY_NONE);
    assert(tc_delivery_published(&d, RELOADS, 1, 1, 1) == TC_DELIVERY_RESTART && tc_delivery_pending(&d));
    tc_delivery_started(&d);
    assert(!tc_delivery_pending(&d));
}

/* rsync: new configuration needs nothing; a new binary restarts it. */
static void rereads(void) {
    struct tc_delivery d = {0, 0};
    tc_delivery_started(&d);
    assert(tc_delivery_published(&d, REREADS, 0, 1, 0) == TC_DELIVERY_NONE && !tc_delivery_pending(&d));
    assert(tc_delivery_published(&d, REREADS, 1, 1, 1) == TC_DELIVERY_RESTART);
    assert(tc_delivery_answering(&d, REREADS) == TC_DELIVERY_NONE && tc_delivery_pending(&d));
}

int main(void) {
    not_running();
    reloads();
    rereads();
    return 0;
}
