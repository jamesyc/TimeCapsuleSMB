#include "common/events.h"
#include <assert.h>
#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>

static int readable(const struct tc_events *events, long usec) {
    fd_set reads;
    struct timeval timeout;
    int maxfd = -1;
    timeout.tv_sec = 0;
    timeout.tv_usec = usec;
    FD_ZERO(&reads);
    tc_events_prepare(events, &reads, &maxfd);
    return select(maxfd + 1, &reads, NULL, NULL, &timeout);
}

/* The host's stand-in for Apple's device notifications (TC_TEST_DISK_EVENTS,
 * a FIFO): a burst of writes is one TC_EVENT_DISK, read by the take itself.
 * The FIFO is open for writing too, so a writer that has gone leaves nothing
 * readable: select does not return at once on end of file. */
static void disk_events(const char *fifo) {
    struct tc_events events;
    int writer;
    assert(!tc_events_init(&events));
    assert(events.disk >= 0);
    assert(readable(&events, 0) == 0);
    writer = open(fifo, O_WRONLY | O_NONBLOCK);
    assert(writer >= 0);
    assert(write(writer, "xy", 2) == 2);
    assert(write(writer, "z", 1) == 1);
    assert(readable(&events, 500000) > 0);
    assert(tc_events_take(&events) == TC_EVENT_DISK);
    assert(tc_events_take(&events) == 0);
    close(writer);
    assert(readable(&events, 100000) == 0);
    tc_events_close(&events);
    assert(events.disk == -1);
}

int main(void) {
    struct tc_events events;
    fd_set reads;
    struct timeval timeout = {1, 0};
    int maxfd = -1, i;
    const char *fifo = getenv("TC_TEST_DISK_EVENTS");
    alarm(10);
    assert(!tc_events_init(&events));
    /* No notifications to read: nothing for select. */
    assert(fifo || events.disk == -1);
    assert(tc_events_take(&events) == 0);
    /* Apple device subscriptions are optional. Signals still wake select on
     * unsupported kernels; a signal before select must not be lost. */
    for (i = 0; i < 10000; i++)
        raise(SIGHUP);
    raise(SIGCHLD);
    FD_ZERO(&reads);
    tc_events_prepare(&events, &reads, &maxfd);
    assert(select(maxfd + 1, &reads, NULL, NULL, &timeout) > 0);
    assert(tc_events_take(&events) == (TC_EVENT_RELOAD | TC_EVENT_CHILD));
    assert(tc_events_take(&events) == 0);
    raise(SIGTERM);
    assert(tc_events_take(&events) == TC_EVENT_STOP);
    tc_events_close(&events);
    assert(events.wake[0] == -1 && events.wake[1] == -1 && events.disk == -1);
    if (fifo)
        disk_events(fifo);
    return 0;
}
