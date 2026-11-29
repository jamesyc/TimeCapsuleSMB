/* linechan.c over a real socketpair: line assembly across reads, an
 * over-long line, EOF, whole-line sends, and the report messages. */
#include "linechan.h"
#include <assert.h>

static void put(int fd, const char *text) {
    assert(write(fd, text, strlen(text)) == (ssize_t)strlen(text));
}

static void nonblocking(int fd) {
    assert(!fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK));
}

static void assembly(void) {
    struct tc_linebuf b;
    char line[TC_LINE_MAX];
    int fds[2];
    memset(&b, 0, sizeof(b));
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, fds));
    nonblocking(fds[1]);
    /* Nothing yet: the peer is there, no line. */
    assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 0);
    /* A line split across two reads. */
    put(fds[0], "delivered 0123");
    assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 0);
    put(fds[0], "456789abcdef\n");
    assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 1);
    assert(!strcmp(line, "delivered 0123456789abcdef"));
    /* Two in one read. */
    put(fds[0], "one\ntwo\n");
    assert(tc_linebuf_read(&b, fds[1]) == 1);
    assert(tc_linebuf_line(&b, line, sizeof(line)) == 1 && !strcmp(line, "one"));
    assert(tc_linebuf_line(&b, line, sizeof(line)) == 1 && !strcmp(line, "two"));
    assert(tc_linebuf_line(&b, line, sizeof(line)) == 0 && b.used == 0);
    /* An over-long line that fits the buffer whole: dropped, reported once,
     * and the next line is whole. */
    {
        char longer[TC_LINE_MAX + 2];
        memset(longer, 'x', TC_LINE_MAX);
        longer[TC_LINE_MAX] = '\n';
        longer[TC_LINE_MAX + 1] = '\0';
        put(fds[0], longer);
        put(fds[0], "after\n");
        assert(tc_linebuf_read(&b, fds[1]) == 1);
        assert(tc_linebuf_line(&b, line, sizeof(line)) == -1);
        assert(tc_linebuf_line(&b, line, sizeof(line)) == 1 && !strcmp(line, "after"));
    }
    /* One longer than the whole buffer: skipped as it comes, across reads,
     * then reported once at its newline. */
    {
        char chunk[sizeof(b.data)];
        memset(chunk, 'y', sizeof(chunk));
        assert(write(fds[0], chunk, sizeof(chunk)) == (ssize_t)sizeof(chunk));
        assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 0);
        assert(b.skipping && b.used == 0);
        put(fds[0], "yyyy\nnext\n");
        assert(tc_linebuf_read(&b, fds[1]) == 1);
        assert(tc_linebuf_line(&b, line, sizeof(line)) == -1);
        assert(tc_linebuf_line(&b, line, sizeof(line)) == 1 && !strcmp(line, "next") && !b.skipping);
    }
    /* A full buffer is not read into (a zero-length read would look like
     * EOF); its lines come out first. */
    {
        memset(b.data, 'z', sizeof(b.data));
        b.used = sizeof(b.data);
        put(fds[0], "waiting\n");
        assert(tc_linebuf_read(&b, fds[1]) == 1 && b.used == sizeof(b.data));
        memset(&b, 0, sizeof(b));
        assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 1);
        assert(!strcmp(line, "waiting"));
    }
    /* Lines sent before the peer closed come out before EOF. */
    put(fds[0], "last\n");
    close(fds[0]);
    assert(tc_linebuf_read(&b, fds[1]) == 1 && tc_linebuf_line(&b, line, sizeof(line)) == 1);
    assert(!strcmp(line, "last"));
    assert(tc_linebuf_read(&b, fds[1]) == 0);
    close(fds[1]);
    /* A descriptor that is not open: an error, not EOF. */
    assert(tc_linebuf_read(&b, fds[1]) == -1);
}

static void sends(void) {
    int fds[2];
    char buffer[64];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, fds));
    nonblocking(fds[0]);
    assert(tc_line_send(fds[0], "report 0123456789abcdef stuck:smbd:biowait:300\n") == 1);
    assert(read(fds[1], buffer, sizeof(buffer)) == 47);
    /* A full socket takes none of it: 0, nothing half-sent. */
    while (write(fds[0], "x", 1) == 1) {}
    assert(errno == EAGAIN || errno == EWOULDBLOCK);
    assert(tc_line_send(fds[0], "delivered 0123456789abcdef\n") == 0);
    /* A peer that is gone: 0 as well (its exit shows elsewhere). SIGPIPE
     * is ignored in both processes that use this. */
    signal(SIGPIPE, SIG_IGN);
    close(fds[1]);
    assert(tc_line_send(fds[0], "delivered 0123456789abcdef\n") == 0);
    close(fds[0]);
}

/* Part of a line: -1, the stream out of step. No real socket does it for a
 * line this short, so TC_TEST_LINE_SHORT_WRITE makes one take half. */
static void partial_send(const char *toggle) {
    int fds[2];
    char buffer[64];
    assert(!socketpair(AF_UNIX, SOCK_STREAM, 0, fds));
    nonblocking(fds[0]);
    assert(setenv("TC_TEST_LINE_SHORT_WRITE", toggle, 1) == 0);
    close(open(toggle, O_WRONLY | O_CREAT, 0600));
    assert(tc_line_send(fds[0], "delivered 0123456789abcdef\n") == -1);
    assert(read(fds[1], buffer, sizeof(buffer)) == 13 && !memcmp(buffer, "delivered 012", 13));
    /* The toggle gone, a whole line goes again. */
    assert(unlink(toggle) == 0);
    assert(tc_line_send(fds[0], "delivered 0123456789abcdef\n") == 1);
    assert(read(fds[1], buffer, sizeof(buffer)) == 27);
    unsetenv("TC_TEST_LINE_SHORT_WRITE");
    close(fds[0]);
    close(fds[1]);
}

/* Formats a line and parses it back as the other end would (without its
 * newline): 1 when both agree on the token and reason. */
static int round_trip(const char *token, const char *reason) {
    char line[TC_LINE_MAX], parsed_token[TC_REPORT_TOKEN_LEN + 1], parsed_reason[TC_REPORT_REASON_MAX + 1];
    size_t length;
    if (!tc_report_format(line, sizeof(line), token, reason)) return 0;
    length = strlen(line);
    assert(length && line[length - 1] == '\n');
    line[length - 1] = '\0';
    assert(tc_report_line(line, parsed_token, parsed_reason));
    assert(!strcmp(parsed_token, token) && !strcmp(parsed_reason, reason));
    return 1;
}

static void messages(void) {
    char token[TC_REPORT_TOKEN_LEN + 1], reason[TC_REPORT_REASON_MAX + 1], longest[TC_REPORT_REASON_MAX + 2];
    char line[TC_LINE_MAX];
    memset(longest, 'r', TC_REPORT_REASON_MAX);
    longest[TC_REPORT_REASON_MAX] = '\0';
    /* What the manager formats, the daemon parses, at every reason length. */
    assert(round_trip("0123456789abcdef", "bufstall:resolved:12"));
    assert(round_trip("0123456789abcdef", "x"));
    assert(round_trip("0123456789abcdef", longest));
    longest[TC_REPORT_REASON_MAX] = 'r';
    longest[TC_REPORT_REASON_MAX + 1] = '\0';
    assert(!round_trip("0123456789abcdef", longest));
    assert(!round_trip("0123456789abcdef", ""));
    assert(!round_trip("0123456789abcdef", "two words"));
    assert(!round_trip("0123456789abcdef", "del\x7f"));
    assert(!round_trip("0123456789ABCDEF", "x"));
    assert(!round_trip("0123456789abcde", "x"));
    assert(!round_trip("0123456789abcdef0", "x"));
    /* Too small a buffer formats nothing. */
    assert(!tc_report_format(line, 20, "0123456789abcdef", "x"));
    /* The answer, both ways. */
    assert(tc_delivered_format(line, sizeof(line), "fedcba9876543210") && !strcmp(line, "delivered fedcba9876543210\n"));
    assert(!tc_delivered_format(line, sizeof(line), "fedcba987654321"));
    line[strlen(line) - 1] = '\0';
    assert(tc_delivered_line(line, token) && !strcmp(token, "fedcba9876543210"));
    /* Malformed lines the parsers refuse. */
    assert(!tc_report_line("report 0123456789abcdef", token, reason));
    assert(!tc_report_line("report 0123456789abcdef two words", token, reason));
    assert(!tc_report_line("report  0123456789abcdef x", token, reason));
    assert(!tc_report_line("delivered 0123456789abcdef", token, reason));
    assert(!tc_delivered_line("delivered fedcba9876543210 extra", token));
    assert(!tc_delivered_line("report fedcba9876543210 x", token));
}

int main(int argc, char **argv) {
    assert(argc == 2); /* a path for the short-write toggle */
    assembly();
    sends();
    partial_send(argv[1]);
    messages();
    return 0;
}
