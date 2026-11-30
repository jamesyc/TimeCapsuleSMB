#ifndef TC_SERVICE_DELIVERY_H
#define TC_SERVICE_DELIVERY_H

/* Whether the running program has the files its unit last published: one
 * explicit machine for smbd and rsync (README, "Delivery"). Each publish is a
 * new version; the program has the version it started with, or the last one
 * delivered to it. How a running program takes a new version is its kind's:
 *
 *   way       a new binary     new configuration
 *   RELOADS   restart          SIGHUP once it answers (smbd: one sent while it
 *                              starts kills it)
 *   REREADS   restart          nothing: it reads its files at each connection
 *                              (rsync)
 *
 * A program that does not run takes every version when it starts. Pure: no
 * I/O; the caller sends the reload or stops the program. */
enum tc_delivery_way { TC_DELIVERY_RELOADS, TC_DELIVERY_REREADS };
enum tc_delivery_action { TC_DELIVERY_NONE, TC_DELIVERY_RELOAD, TC_DELIVERY_RESTART };

struct tc_delivery {
    unsigned published, delivered;
};

enum tc_delivery_action tc_delivery_published(struct tc_delivery *, enum tc_delivery_way, int new_binary, int running,
                                              int answers);
/* The program starts with the files published now. */
void tc_delivery_started(struct tc_delivery *);
/* Each audit that finds clients can reach it. */
enum tc_delivery_action tc_delivery_answering(struct tc_delivery *, enum tc_delivery_way);
static inline int tc_delivery_pending(const struct tc_delivery *d) {
    return d->delivered != d->published;
}
#endif
