#include "linechan.h"
#include "testhook.h"

int tc_linebuf_read(struct tc_linebuf *b, int fd) {
    ssize_t n;
    if (b->used == sizeof(b->data))
        return 1;
    do {
        n = read(fd, b->data + b->used, sizeof(b->data) - b->used);
    } while (n < 0 && errno == EINTR);
    if (n > 0) {
        b->used += (size_t)n;
        return 1;
    }
    if (n == 0)
        return 0;
    return errno == EAGAIN || errno == EWOULDBLOCK ? 1 : -1;
}

int tc_linebuf_line(struct tc_linebuf *b, char *out, size_t cap) {
    char *newline = memchr(b->data, '\n', b->used);
    size_t length;
    if (!newline) {
        /* A full buffer without a newline holds a line that cannot fit:
         * drop what is here and the rest of it as it comes. */
        if (b->used == sizeof(b->data)) {
            b->used = 0;
            b->skipping = 1;
        }
        return 0;
    }
    length = (size_t)(newline - b->data);
    if (b->skipping || length + 1 > TC_LINE_MAX || length + 1 > cap) {
        /* Its end: reported here, once, however much of it was dropped. */
        b->skipping = 0;
        memmove(b->data, newline + 1, b->used - length - 1);
        b->used -= length + 1;
        return -1;
    }
    memcpy(out, b->data, length);
    out[length] = '\0';
    memmove(b->data, newline + 1, b->used - length - 1);
    b->used -= length + 1;
    return 1;
}

int tc_line_send(int fd, const char *line) {
    size_t length = strlen(line);
    ssize_t n;
    do {
        /* No socket takes part of a line this short (BSD writes a small
         * buffer whole or not at all, and Linux sends it as one buffer), so
         * tests make one: half the line while the file
         * TC_TEST_LINE_SHORT_WRITE names exists. */
        n = write(fd, line, tc_test_file("TC_TEST_LINE_SHORT_WRITE") ? length / 2 : length);
    } while (n < 0 && errno == EINTR);
    if (n == (ssize_t)length)
        return 1;
    return n <= 0 ? 0 : -1;
}

static int token_valid(const char *token, size_t length) {
    size_t i;
    if (length != TC_REPORT_TOKEN_LEN)
        return 0;
    for (i = 0; i < length; i++)
        if (!((token[i] >= '0' && token[i] <= '9') || (token[i] >= 'a' && token[i] <= 'f')))
            return 0;
    return 1;
}

static int reason_valid(const char *reason, size_t length) {
    size_t i;
    if (!length || length > TC_REPORT_REASON_MAX)
        return 0;
    for (i = 0; i < length; i++)
        if ((unsigned char)reason[i] < 0x21 || (unsigned char)reason[i] > 0x7e)
            return 0;
    return 1;
}

int tc_report_format(char *out, size_t cap, const char *token, const char *reason) {
    int n;
    if (!token_valid(token, strlen(token)) || !reason_valid(reason, strlen(reason)))
        return 0;
    n = snprintf(out, cap, "report %s %s\n", token, reason);
    return n > 0 && (size_t)n < cap && (size_t)n < TC_LINE_MAX;
}

int tc_delivered_format(char *out, size_t cap, const char *token) {
    int n;
    if (!token_valid(token, strlen(token)))
        return 0;
    n = snprintf(out, cap, "delivered %s\n", token);
    return n > 0 && (size_t)n < cap && (size_t)n < TC_LINE_MAX;
}

int tc_report_line(const char *line, char token[TC_REPORT_TOKEN_LEN + 1], char reason[TC_REPORT_REASON_MAX + 1]) {
    static const char word[] = "report ";
    const char *rest;
    if (strncmp(line, word, sizeof(word) - 1))
        return 0;
    line += sizeof(word) - 1;
    rest = strchr(line, ' ');
    if (!rest || !token_valid(line, (size_t)(rest - line)) || !reason_valid(rest + 1, strlen(rest + 1)))
        return 0;
    memcpy(token, line, TC_REPORT_TOKEN_LEN);
    token[TC_REPORT_TOKEN_LEN] = '\0';
    strcpy(reason, rest + 1);
    return 1;
}

int tc_delivered_line(const char *line, char token[TC_REPORT_TOKEN_LEN + 1]) {
    static const char word[] = "delivered ";
    if (strncmp(line, word, sizeof(word) - 1))
        return 0;
    line += sizeof(word) - 1;
    if (!token_valid(line, strlen(line)))
        return 0;
    memcpy(token, line, TC_REPORT_TOKEN_LEN + 1);
    return 1;
}
