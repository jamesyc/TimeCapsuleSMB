#ifndef TC_EVENTS_H
#define TC_EVENTS_H
#include "platform.h"

/* What tc_events_take returns. TC_EVENT_DISK: Apple's device notifications
 * (a disk attached or detached) arrived. tc_events_take reads them every
 * pass, so each descriptor tc_events_prepare adds to select is read on every
 * pass too, whatever the caller does with the result: one left unread would
 * make select return at once until it is. */
enum { TC_EVENT_STOP = 1, TC_EVENT_CHILD = 2, TC_EVENT_RELOAD = 4, TC_EVENT_DISK = 8 };
struct tc_events {
    int wake[2], disk;
    volatile sig_atomic_t pending;
};
int tc_events_init(struct tc_events *);
void tc_events_close(struct tc_events *);
void tc_events_prepare(const struct tc_events *, fd_set *, int *maxfd);
unsigned tc_events_take(struct tc_events *);
#endif
