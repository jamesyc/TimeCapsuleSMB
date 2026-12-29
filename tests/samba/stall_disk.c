/*
 * LD_PRELOAD library for tests/samba/stall_clients.py: while the file
 * /run/frozen has any content, every call here that names a file under /srv
 * waits, in every smbd alike, as on a device whose disk stopped answering.
 * The first to wait creates /run/stuck, so that a test can tell.
 * Logs, locks and passwords live elsewhere and keep working.
 *
 * These are the calls smbd makes on a share's files, under both names glibc
 * gives those that take an offset or a stat. Not held: close(), fcntl(),
 * readdir() on a folder that is open already, and plain read(), write() and
 * sendfile(), which smbd uses for sockets and its own files.
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/xattr.h>
#include <unistd.h>

#define SHARES "/srv"
#define FROZEN "/run/frozen"
#define STUCK "/run/stuck"

/* The next definition of the function this macro is used in. */
#define REAL(name) \
	static __typeof__(name) *real; \
	if (real == NULL) { \
		real = (__typeof__(name) *)dlsym(RTLD_NEXT, #name); \
	}

static int frozen(void)
{
	REAL(stat)
	struct stat st;

	return real(FROZEN, &st) == 0 && st.st_size > 0;
}

/* Whether path, relative to dirfd, or dirfd itself (path NULL) is on the disk. */
static int on_disk(int dirfd, const char *path)
{
	char link[64], target[PATH_MAX];
	ssize_t length;

	if (path != NULL && path[0] == '/') {
		return strncmp(path, SHARES, strlen(SHARES)) == 0;
	}
	if (dirfd == AT_FDCWD) {
		snprintf(link, sizeof(link), "/proc/self/cwd");
	} else {
		snprintf(link, sizeof(link), "/proc/self/fd/%d", dirfd);
	}
	length = readlink(link, target, sizeof(target) - 1);
	if (length <= 0) {
		return 0;
	}
	target[length] = '\0';
	return strncmp(target, SHARES, strlen(SHARES)) == 0;
}

static void wait_for_disk(int dirfd, const char *path)
{
	if (!frozen() || !on_disk(dirfd, path)) {
		return;
	}
	close(creat(STUCK, 0644));
	while (frozen()) {
		usleep(50000);
	}
}

#define OPEN_MODE(flags) \
	mode_t mode = 0; \
	if ((flags) & (O_CREAT | O_TMPFILE)) { \
		va_list args; \
		va_start(args, flags); \
		mode = (mode_t)va_arg(args, int); \
		va_end(args); \
	}

int open(const char *path, int flags, ...)
{
	REAL(open)
	OPEN_MODE(flags)
	wait_for_disk(AT_FDCWD, path);
	return real(path, flags, mode);
}

int open64(const char *path, int flags, ...)
{
	REAL(open64)
	OPEN_MODE(flags)
	wait_for_disk(AT_FDCWD, path);
	return real(path, flags, mode);
}

int openat(int dirfd, const char *path, int flags, ...)
{
	REAL(openat)
	OPEN_MODE(flags)
	wait_for_disk(dirfd, path);
	return real(dirfd, path, flags, mode);
}

int openat64(int dirfd, const char *path, int flags, ...)
{
	REAL(openat64)
	OPEN_MODE(flags)
	wait_for_disk(dirfd, path);
	return real(dirfd, path, flags, mode);
}

#define HOLD(type, name, proto, args, dirfd, path) \
	type name proto \
	{ \
		REAL(name) \
		wait_for_disk(dirfd, path); \
		return real args; \
	}

#define AT(type, name, proto, args) HOLD(type, name, proto, args, d, p)
#define ON_PATH(type, name, proto, args) HOLD(type, name, proto, args, AT_FDCWD, p)
#define ON_FD(type, name, proto, args) HOLD(type, name, proto, args, d, NULL)

AT(int, fstatat, (int d, const char *p, struct stat *s, int f), (d, p, s, f))
AT(int, fstatat64, (int d, const char *p, struct stat64 *s, int f), (d, p, s, f))
AT(int, mkdirat, (int d, const char *p, mode_t m), (d, p, m))
AT(int, unlinkat, (int d, const char *p, int f), (d, p, f))
AT(int, utimensat, (int d, const char *p, const struct timespec t[2], int f), (d, p, t, f))
AT(int, linkat, (int d, const char *p, int e, const char *q, int f), (d, p, e, q, f))
AT(int, renameat, (int d, const char *p, int e, const char *q), (d, p, e, q))
AT(int, renameat2, (int d, const char *p, int e, const char *q, unsigned f), (d, p, e, q, f))
AT(int, symlinkat, (const char *q, int d, const char *p), (q, d, p))
AT(ssize_t, readlinkat, (int d, const char *p, char *b, size_t n), (d, p, b, n))

ON_PATH(int, stat, (const char *p, struct stat *s), (p, s))
ON_PATH(int, stat64, (const char *p, struct stat64 *s), (p, s))
ON_PATH(int, lstat, (const char *p, struct stat *s), (p, s))
ON_PATH(int, lstat64, (const char *p, struct stat64 *s), (p, s))
ON_PATH(int, statvfs, (const char *p, struct statvfs *s), (p, s))
ON_PATH(int, statvfs64, (const char *p, struct statvfs64 *s), (p, s))
ON_PATH(int, chdir, (const char *p), (p))
ON_PATH(int, mkdir, (const char *p, mode_t m), (p, m))
ON_PATH(int, unlink, (const char *p), (p))
ON_PATH(int, rename, (const char *p, const char *q), (p, q))
ON_PATH(DIR *, opendir, (const char *p), (p))
ON_PATH(ssize_t, getxattr, (const char *p, const char *a, void *b, size_t n), (p, a, b, n))
ON_PATH(ssize_t, listxattr, (const char *p, char *b, size_t n), (p, b, n))
ON_PATH(int, setxattr, (const char *p, const char *a, const void *b, size_t n, int f), (p, a, b, n, f))
ON_PATH(int, removexattr, (const char *p, const char *a), (p, a))

ON_FD(int, fstat, (int d, struct stat *s), (d, s))
ON_FD(int, fstat64, (int d, struct stat64 *s), (d, s))
ON_FD(int, fstatfs, (int d, struct statfs *s), (d, s))
ON_FD(int, fstatfs64, (int d, struct statfs64 *s), (d, s))
ON_FD(int, fstatvfs, (int d, struct statvfs *s), (d, s))
ON_FD(int, fstatvfs64, (int d, struct statvfs64 *s), (d, s))
ON_FD(int, fchdir, (int d), (d))
ON_FD(int, fchmod, (int d, mode_t m), (d, m))
ON_FD(int, fchown, (int d, uid_t u, gid_t g), (d, u, g))
ON_FD(int, fsync, (int d), (d))
ON_FD(int, fdatasync, (int d), (d))
ON_FD(int, futimens, (int d, const struct timespec t[2]), (d, t))
ON_FD(int, ftruncate, (int d, off_t n), (d, n))
ON_FD(int, ftruncate64, (int d, off64_t n), (d, n))
ON_FD(int, fallocate, (int d, int m, off_t o, off_t n), (d, m, o, n))
ON_FD(int, fallocate64, (int d, int m, off64_t o, off64_t n), (d, m, o, n))
ON_FD(int, posix_fallocate, (int d, off_t o, off_t n), (d, o, n))
ON_FD(int, posix_fallocate64, (int d, off64_t o, off64_t n), (d, o, n))
ON_FD(ssize_t, pread, (int d, void *b, size_t n, off_t o), (d, b, n, o))
ON_FD(ssize_t, pread64, (int d, void *b, size_t n, off64_t o), (d, b, n, o))
ON_FD(ssize_t, pwrite, (int d, const void *b, size_t n, off_t o), (d, b, n, o))
ON_FD(ssize_t, pwrite64, (int d, const void *b, size_t n, off64_t o), (d, b, n, o))
ON_FD(ssize_t, fgetxattr, (int d, const char *a, void *b, size_t n), (d, a, b, n))
ON_FD(ssize_t, flistxattr, (int d, char *b, size_t n), (d, b, n))
ON_FD(int, fsetxattr, (int d, const char *a, const void *b, size_t n, int f), (d, a, b, n, f))
ON_FD(int, fremovexattr, (int d, const char *a), (d, a))
