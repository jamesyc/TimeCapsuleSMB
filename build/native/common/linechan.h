#ifndef TC_LINECHAN_H
#define TC_LINECHAN_H
#include "platform.h"

/* The manager and its telemetry daemon talk over the daemon's stdin, a
 * socketpair (process.c, tc_child_fork_duplex), in short text lines:
 *
 *   manager -> daemon   report <token> <reason>
 *   daemon -> manager   delivered <token>
 *
 * token: 16 lowercase hex digits; reason: 1-63 bytes from 0x21 to 0x7e,
 * as the manager's report reasons are. At most one line is ever
 * outstanding each way (one report handed at a time), so a line goes in
 * one write() or not at all, and neither side keeps a transmit buffer.
 * The receive side assembles lines; neither selects on the socket (each
 * reads once a pass, a second at most). */

/* Room for one line, its newline and NUL included. */
#define TC_LINE_MAX 96
#define TC_REPORT_TOKEN_LEN 16
#define TC_REPORT_REASON_MAX 63

struct tc_linebuf {
    char data[2 * TC_LINE_MAX];
    size_t used;
    int skipping; /* dropping an over-long line up to its newline */
};

/* Reads what fd holds now, without blocking, into b (none when b is full:
 * pop its lines first). 1 while the peer is there (bytes read, or none
 * yet); 0 at EOF; -1 on another error. Lines read before EOF stay in b. */
int tc_linebuf_read(struct tc_linebuf *b, int fd);
/* Pops the next complete line into out (cap bytes, NUL-terminated, without
 * its newline): 1. None complete yet: 0. A line too long for TC_LINE_MAX
 * is dropped up to its newline and reported once as -1. */
int tc_linebuf_line(struct tc_linebuf *b, char *out, size_t cap);

/* Writes line, which ends in a newline, in one write(): 1 when all of it
 * went; 0 when none did (full, interrupted, or the peer is gone: its exit
 * shows elsewhere); -1 when only part did, which leaves the stream out of
 * step and the channel unusable. */
int tc_line_send(int fd, const char *line);

/* The two lines, newline included, into out (cap bytes): 1 when token and
 * reason are valid and the line fits, else 0 and nothing to send. */
int tc_report_format(char *out, size_t cap, const char *token, const char *reason);
int tc_delivered_format(char *out, size_t cap, const char *token);
/* Parses "report <token> <reason>" into token and reason: 1 when valid. */
int tc_report_line(const char *line, char token[TC_REPORT_TOKEN_LEN + 1], char reason[TC_REPORT_REASON_MAX + 1]);
/* Parses "delivered <token>": 1 when valid. */
int tc_delivered_line(const char *line, char token[TC_REPORT_TOKEN_LEN + 1]);
#endif
