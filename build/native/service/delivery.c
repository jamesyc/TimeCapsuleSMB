#include "delivery.h"

enum tc_delivery_action tc_delivery_published(struct tc_delivery *d, enum tc_delivery_way way, int new_binary,
                                              int running, int answers) {
    d->published++;
    if (!running)
        return TC_DELIVERY_NONE;
    if (new_binary)
        return TC_DELIVERY_RESTART;
    if (way == TC_DELIVERY_RELOADS && !answers)
        return TC_DELIVERY_NONE; /* held until it answers */
    d->delivered = d->published;
    return way == TC_DELIVERY_RELOADS ? TC_DELIVERY_RELOAD : TC_DELIVERY_NONE;
}

void tc_delivery_started(struct tc_delivery *d) {
    d->delivered = d->published;
}

enum tc_delivery_action tc_delivery_answering(struct tc_delivery *d, enum tc_delivery_way way) {
    if (way != TC_DELIVERY_RELOADS || !tc_delivery_pending(d))
        return TC_DELIVERY_NONE;
    d->delivered = d->published;
    return TC_DELIVERY_RELOAD;
}
