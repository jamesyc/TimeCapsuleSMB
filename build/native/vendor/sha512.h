#ifndef TC_SHA512_H
#define TC_SHA512_H
/* SHA-512 of the n bytes at m into out[64] (sha512.c). Returns 0. */
int tc_sha512(unsigned char *out, const unsigned char *m, unsigned long long n);
#endif
