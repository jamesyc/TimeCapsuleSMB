/* Unit tests for the one-shot HFS migrator. These include the production
 * parser and migration code with only the AirPort private syscalls mocked. */
#include "includes.h"
#include "system/filesys.h"
#include "lib/dbwrap/dbwrap.h"
#include "lib/util/sys_rw.h"
#if defined(__NetBSD__)
#include <sys/statvfs.h>
#include <sys/resource.h>
#endif

/* Linux aliases ENOATTR to ENODATA; keep them distinct there so a missing
 * attribute and missing data cannot be confused. NetBSD and macOS already
 * separate them, and the real xattr_tdb library returns the platform value,
 * so overriding it there would make the production check miss its own errno. */
#if ENOATTR == ENODATA
#undef ENOATTR
#define ENOATTR 193
#endif
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%s:%d: %s (errno=%d)\n", __FILE__, __LINE__, #x, errno); fflush(stderr); _exit(90); } } while (0)

/*
 * The cases that must run off HFS make their scratch under /tmp. On NetBSD 4
 * /tmp is a 10 MB RAM disk with a few hundred KB free, too little for the
 * oversized cases, so tests/samba/check.py names another non-HFS directory in
 * TC_MIGRATE_SCRATCH there: its drivers' RAM disk, a UFS mfs like /tmp. This
 * swaps a template's "/tmp" for it in place; other paths (the hfs case's, on
 * TMPDIR) are left alone.
 */
static char *scratch_path(char *template, size_t size)
{
	const char *base = getenv("TC_MIGRATE_SCRATCH");
	char rest[PATH_MAX];

	if (base == NULL || *base == '\0' || strncmp(template, "/tmp/", 5) != 0) {
		return template;
	}
	CHECK((size_t)snprintf(rest, sizeof(rest), "%s", template + 4) < sizeof(rest));
	CHECK((size_t)snprintf(template, size, "%s%s", base, rest) < size);
	return template;
}

struct test_xattr {
	bool exists;
	char name[128];
	uint8_t value[4096];
	size_t size;
};

static struct test_xattr test_xattrs[16];

/* The hfs case runs against Apple's kernel on a device: while it runs, the
 * mocked AirPort xattr syscalls below pass through to the real ones (the
 * same numbers on NetBSD 4 and 6). Other platforms never set it. */
static bool real_hfs;
#if defined(__NetBSD__)
#define TC_REAL_XATTR_SYSCALL(...) do { if (real_hfs) return syscall(__VA_ARGS__); } while (0)
#else
#define TC_REAL_XATTR_SYSCALL(...) do { } while (0)
#endif

static void reset_xattrs(void)
{
	ZERO_ARRAY(test_xattrs);
	errno = 0;
}

static struct test_xattr *find_xattr(const char *name)
{
	size_t i;

	for (i = 0; i < ARRAY_SIZE(test_xattrs); i++) {
		if (test_xattrs[i].exists &&
		    strcmp(test_xattrs[i].name, name) == 0)
		{
			return &test_xattrs[i];
		}
	}
	return NULL;
}

static long test_migrate_syscall_377(int fd,
				     const char *name,
				     const void *value,
				     size_t size,
				     int flags)
{
	struct test_xattr *xattr;
	size_t i;

	TC_REAL_XATTR_SYSCALL(377, fd, name, value, size, flags);
	xattr = find_xattr(name);
	(void)fd;
	(void)flags;
	if (size > sizeof(test_xattrs[0].value)) {
		errno = E2BIG;
		return -1;
	}
	/* Apple's kernels keep no all-zero FinderInfo: the write succeeds and
	 * removes the attribute, so a read reports it missing (NetBSD 6 and
	 * NetBSD 4 LE; the hfs case checks it on the device). */
	if (strcmp(name, "com.apple.FinderInfo") == 0 && size == 32 &&
	    all_zero(value, size))
	{
		if (xattr != NULL) {
			ZERO_STRUCTP(xattr);
		}
		return 0;
	}
	if (xattr == NULL) {
		for (i = 0; i < ARRAY_SIZE(test_xattrs); i++) {
			if (!test_xattrs[i].exists) {
				xattr = &test_xattrs[i];
				break;
			}
		}
	}
	if (xattr == NULL) {
		errno = ENOSPC;
		return -1;
	}
	xattr->exists = true;
	snprintf(xattr->name, sizeof(xattr->name), "%s", name);
	memcpy(xattr->value, value, size);
	xattr->size = size;
	return 0;
}

static long test_migrate_syscall_380(int fd,
				     const char *name,
				     void *value,
				     size_t size)
{
	struct test_xattr *xattr;

	TC_REAL_XATTR_SYSCALL(380, fd, name, value, size);
	xattr = find_xattr(name);
	(void)fd;
	if (xattr == NULL) {
		errno = ENOATTR;
		return -1;
	}
	if (value == NULL) {
		return xattr->size;
	}
	if (size < xattr->size) {
		errno = ERANGE;
		return -1;
	}
	memcpy(value, xattr->value, xattr->size);
	return xattr->size;
}

static long test_migrate_syscall_383(int fd, char *list, size_t size)
{
	size_t required = 0;
	size_t i;

	TC_REAL_XATTR_SYSCALL(383, fd, list, size);
	(void)fd;
	for (i = 0; i < ARRAY_SIZE(test_xattrs); i++) {
		if (test_xattrs[i].exists) {
			required += strlen(test_xattrs[i].name) + 1;
		}
	}
	if (list == NULL) {
		return required;
	}
	if (size < required) {
		errno = ERANGE;
		return -1;
	}
	required = 0;
	for (i = 0; i < ARRAY_SIZE(test_xattrs); i++) {
		size_t name_size;

		if (!test_xattrs[i].exists) {
			continue;
		}
		name_size = strlen(test_xattrs[i].name) + 1;
		memcpy(list + required, test_xattrs[i].name, name_size);
		required += name_size;
	}
	return required;
}

static long test_migrate_syscall_386(int fd, const char *name)
{
	struct test_xattr *xattr;

	TC_REAL_XATTR_SYSCALL(386, fd, name);
	xattr = find_xattr(name);
	(void)fd;
	if (xattr == NULL) {
		errno = ENOATTR;
		return -1;
	}
	ZERO_STRUCTP(xattr);
	return 0;
}

static int test_migrate_flock(int fd, int operation)
{
	(void)fd;
	CHECK(operation == LOCK_EX || operation == LOCK_UN);
	return 0;
}

#define TC_AIRPORT_NATIVE_XATTR_SYSCALLS 1
#define TC_MIGRATE_CALL(number) TC_MIGRATE_CALL_I(number)
#define TC_MIGRATE_CALL_I(number) test_migrate_syscall_##number
#define TC_AIRPORT_XATTR_SYSCALL(number, ...) \
	TC_MIGRATE_CALL(number)(__VA_ARGS__)
#define TC_AIRPORT_XATTR_FLOCK(fd, operation) test_migrate_flock((fd), (operation))
#define TC_AIRPORT_PATH_IS_HFS(path) true
/* The migrator calls only the fd helpers. The path helpers (tc_airport_l*xattr)
 * are unused static inlines, so these need a declaration and no definition. */
long test_migrate_syscall_376(const char *path, const char *name, const void *value, size_t size, int flags);
long test_migrate_syscall_379(const char *path, const char *name, void *value, size_t size);
long test_migrate_syscall_382(const char *path, char *list, size_t size);
long test_migrate_syscall_385(const char *path, const char *name);
static int injected_read_fd = -2;
static off_t injected_read_offset;
static ino_t injected_read_inode;
static int interrupted_reads;
static bool partial_reads;
static bool directory_read_error;
static bool commit_error;
/* Commits that succeed before commit_error takes effect (-1: from the first). */
static int commits_before_error = -1;
static int fsync_error;              /* errno the fsync hook fails with (0 = real fsync) */
static unsigned progress_resets;

static void migration_test_progress(void)
{
	progress_resets++;
}

/* The progress line's clock: each reading advances it by the step, so a step
 * of 0 holds time still and one past the interval allows a line every read. */
static time_t migration_test_now;
static time_t migration_test_clock_step;

static time_t migration_test_clock(void)
{
	migration_test_now += migration_test_clock_step;
	return migration_test_now;
}

static int migration_test_fsync(int fd)
{
	if (fsync_error != 0) {
		errno = fsync_error;
		return -1;
	}
	return fsync(fd);
}

static int collection_allocations_before_failure = -1;
static ssize_t migration_test_pread(int fd, void *value, size_t size, off_t offset)
{
	if (interrupted_reads > 0) {
		interrupted_reads--; errno = EINTR; return -1;
	}
	struct stat read_st;
	if ((fd == injected_read_fd || (injected_read_inode != 0 &&
	    fstat(fd, &read_st) == 0 && read_st.st_ino == injected_read_inode)) &&
	    offset >= injected_read_offset) {
		errno = EIO; return -1;
	}
	if (partial_reads && size > 1) { size /= 2; }
	return pread(fd, value, size, offset);
}
static struct dirent *migration_test_readdir(DIR *dir)
{
	if (directory_read_error) { errno = EIO; return NULL; }
	return readdir(dir);
}
/* Names whose lstat fails, the way Apple's HFS fails a shortened long name
 * (ENOENT) or a too-long path (ENAMETOOLONG). Matched on the last component. */
static struct { const char *name; int error; } failed_lstats[6];
/* The walk's first lstat below this directory replaces it with an empty
 * one, as if Apple unmounted the volume mid-walk. */
static const char *vanishing_root;
static char vanished_to[PATH_MAX];
static int migration_test_lstat(const char *path, struct stat *st)
{
	const char *slash = strrchr(path, '/');
	size_t i;

	if (vanishing_root != NULL && vanished_to[0] == '\0' &&
	    strcmp(path, vanishing_root) != 0)
	{
		CHECK((size_t)snprintf(vanished_to, sizeof(vanished_to), "%s.gone", vanishing_root) <
		      sizeof(vanished_to));
		CHECK(rename(vanishing_root, vanished_to) == 0 && mkdir(vanishing_root, 0700) == 0);
	}
	for (i = 0; slash != NULL && i < ARRAY_SIZE(failed_lstats); i++) {
		if (failed_lstats[i].name != NULL && strcmp(slash + 1, failed_lstats[i].name) == 0) {
			errno = failed_lstats[i].error;
			return -1;
		}
	}
	return lstat(path, st);
}
/* A name whose open fails after its lstat succeeded, as when it is renamed
 * between the two. Matched on the last component. */
static const char *failed_open;
static int failed_open_error;
static int migration_test_open(const char *path, int flags)
{
	const char *slash = strrchr(path, '/');

	if (failed_open != NULL && slash != NULL && strcmp(slash + 1, failed_open) == 0) {
		errno = failed_open_error;
		return -1;
	}
	return open(path, flags);
}
static int migration_test_commit(struct db_context *db)
{
	if (commit_error && commits_before_error > 0) {
		commits_before_error--;
		return dbwrap_transaction_commit(db);
	}
	if (commit_error) { dbwrap_transaction_cancel(db); errno = EIO; return -1; }
	return dbwrap_transaction_commit(db);
}
static void *migration_test_talloc_realloc_array(
	const void *ctx, void *ptr, size_t el_size, unsigned count, const char *name)
{
	if (collection_allocations_before_failure == 0) {
		errno = ENOMEM;
		return NULL;
	}
	if (collection_allocations_before_failure > 0) {
		collection_allocations_before_failure--;
	}
	return _talloc_realloc_array(ctx, ptr, el_size, count, name);
}
/* Bytes the kernel takes but a later read does not give back. */
static bool corrupt_writes;
static ssize_t migration_test_pwrite_full(int fd, const void *buf, size_t count, off_t offset)
{
	ssize_t written = sys_pwrite_full(fd, buf, count, offset);

	if (corrupt_writes && written > 0) {
		uint8_t flipped = ~((const uint8_t *)buf)[0];
		CHECK(pwrite(fd, &flipped, 1, offset) == 1);
	}
	return written;
}
#define sys_pwrite_full migration_test_pwrite_full
#define pread migration_test_pread
#define readdir migration_test_readdir
#define TC_MIGRATE_LSTAT(path, st) migration_test_lstat((path), (st))
#define TC_MIGRATE_OPEN(path, flags) migration_test_open((path), (flags))
#define fsync migration_test_fsync
#define dbwrap_transaction_commit migration_test_commit
#define TC_MIGRATION_PROGRESS_HOOK() migration_test_progress()
#define TC_PROGRESS_CLOCK() migration_test_clock()
/* Read the clock on every entry, so a few-file walk exercises the interval. */
#define TC_PROGRESS_STRIDE 1
/* The memory deploy may take for its keys (tc_collect_tdb_key): what a test
 * sets, or the kernel's own answer while it is 0. */
static uint64_t memory_available;
static uint64_t tc_memory_available(void);
static uint64_t migration_test_memory_available(void)
{
	return memory_available != 0 ? memory_available : tc_memory_available();
}
#define TC_MEMORY_AVAILABLE() migration_test_memory_available()
/* Production refuses a resource fork on any directory. The resource fixtures
 * fake a file's fork with a directory, so here only the inode a test names
 * is a folder; the hfs case uses the production rule on the real kernel. */
static ino_t test_folder_inode;
#define TC_MIGRATE_HOLDS_RESOURCE_FORK(st) \
	(real_hfs ? TC_HFS_HOLDS_RESOURCE_FORK(st) : (st)->st_ino != test_folder_inode)
#undef talloc_realloc
#define talloc_realloc(ctx, ptr, type, count) \
	(type *)migration_test_talloc_realloc_array( \
		ctx, ptr, sizeof(type), count, #type)
#define main tc_xattr_hfs_migrate_program_main
#include "../utils/tc_xattr_hfs_migrate.c"
#undef main
#undef talloc_realloc
#undef sys_pwrite_full
#undef pread
#undef readdir
#undef TC_MIGRATE_LSTAT
#undef TC_MIGRATE_OPEN
#undef fsync
#undef sync
#undef dbwrap_transaction_commit
#undef TC_MIGRATION_PROGRESS_HOOK
#undef TC_PROGRESS_CLOCK
#undef TC_MEMORY_AVAILABLE

static int write_all(int fd, const void *value, size_t size)
{
	const uint8_t *bytes = value;
	size_t done = 0;

	while (done < size) {
		ssize_t ret = write(fd, bytes + done, size - done);

		if (ret <= 0) {
			return -1;
		}
		done += ret;
	}
	return 0;
}

static int child_exit_status(pid_t child)
{
	int status;

	CHECK(waitpid(child, &status, 0) == child);
	CHECK(WIFEXITED(status));
	return WEXITSTATUS(status);
}

/* Send stderr to a scratch file until stderr_capture_end() reads it back. */
static int stderr_capture_begin(int *saved)
{
	char capture[PATH_MAX] = "/tmp/tc-migrate-stderr.XXXXXX";
	int capture_fd = mkstemp(scratch_path(capture, sizeof(capture)));

	*saved = dup(STDERR_FILENO);
	CHECK(capture_fd != -1 && *saved != -1);
	unlink(capture);
	fflush(stderr);
	CHECK(dup2(capture_fd, STDERR_FILENO) != -1);
	return capture_fd;
}

static void stderr_capture_end(int capture_fd, int saved, char *buffer, size_t size)
{
	ssize_t got;

	fflush(stderr);
	CHECK(dup2(saved, STDERR_FILENO) != -1);
	close(saved);
	got = pread(capture_fd, buffer, size - 1, 0);
	CHECK(got >= 0);
	buffer[got] = '\0';
	close(capture_fd);
}

static void test_guard(void)
{
	char root[PATH_MAX] = "/tmp/tc-migrate-guard.XXXXXX";
	char log[PATH_MAX];
	char fifo[PATH_MAX];
	char capture[PATH_MAX] = "/tmp/tc-migrate-guard-output.XXXXXX";
	struct itimerval timer;
	pid_t child;
	int capture_fd;
	int saved_stdout;
	char *guarded[] = {"migrate", "--stall-seconds", "1", "--log", log,
		"inspect-root", root, NULL};
	char *invalid_zero[] = {"migrate", "--stall-seconds", "0", "inspect-root", root, NULL};
	char *invalid_duplicate[] = {"migrate", "--stall-seconds", "1",
		"--stall-seconds", "2", "inspect-root", root, NULL};
	char *invalid_log[] = {"migrate", "--log", log, "inspect-root", root, NULL};

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(log, sizeof(log), "%s/log", root);
	snprintf(fifo, sizeof(fifo), "%s/fifo", root);
	CHECK(tc_xattr_hfs_migrate_program_main(5, invalid_zero) == 2);
	CHECK(tc_xattr_hfs_migrate_program_main(7, invalid_duplicate) == 2);
	CHECK(tc_xattr_hfs_migrate_program_main(5, invalid_log) == 2);

	CHECK(mkfifo(fifo, 0600) == 0);
	child = fork(); CHECK(child >= 0);
	if (child == 0) {
		char *stalled[] = {"migrate", "--stall-seconds", "1", "--log", fifo,
			"inspect-root", root, NULL};
		_exit(tc_xattr_hfs_migrate_program_main(7, stalled));
	}
	CHECK(child_exit_status(child) == TC_STALL_EXIT);
	unlink(fifo);

	child = fork(); CHECK(child >= 0);
	if (child == 0) {
		int i;
		CHECK(tc_guard_start(1) == 0);
		for (i = 0; i < 3; i++) {
			usleep(600000);
			tc_progress();
		}
		_exit(tc_guard_finish(0));
	}
	CHECK(child_exit_status(child) == 0);

	capture_fd = mkstemp(scratch_path(capture, sizeof(capture)));
	saved_stdout = dup(STDOUT_FILENO);
	CHECK(capture_fd >= 0 && saved_stdout >= 0);
	CHECK(dup2(capture_fd, STDOUT_FILENO) >= 0);
	CHECK(tc_xattr_hfs_migrate_program_main(7, guarded) == 0);
	CHECK(dup2(saved_stdout, STDOUT_FILENO) >= 0);
	close(saved_stdout); close(capture_fd); unlink(capture);
	CHECK(getitimer(ITIMER_REAL, &timer) == 0 && !timerisset(&timer.it_value));
	CHECK(write(STDERR_FILENO, "", 0) == 0);

	child = fork(); CHECK(child >= 0);
	if (child == 0) {
		char *flush_failure[] = {"migrate", "--stall-seconds", "1",
			"inspect-root", root, NULL};
		close(STDOUT_FILENO);
		_exit(tc_xattr_hfs_migrate_program_main(5, flush_failure));
	}
	CHECK(child_exit_status(child) == 4);
	unlink(log); rmdir(root);
}

static void make_appledouble(uint8_t *value,
			     size_t size,
			     uint32_t finder_length,
			     const void *resource,
			     uint32_t resource_length)
{
	uint32_t resource_offset = TC_AD_HEADER_SIZE + 2 * TC_AD_ENTRY_SIZE +
		finder_length;

	CHECK(size == resource_offset + resource_length);
	ZERO_ARRAY_LEN(value, size);
	PUSH_BE_U32(value, 0, TC_AD_MAGIC);
	PUSH_BE_U32(value, 4, TC_AD_VERSION);
	memcpy(value + TC_AD_FILLER_OFFSET, "Netatalk        ", TC_AD_FILLER_SIZE);
	PUSH_BE_U16(value, 24, 2);
	PUSH_BE_U32(value, 26, TC_AD_FINDERI);
	PUSH_BE_U32(value, 30, TC_AD_HEADER_SIZE + 2 * TC_AD_ENTRY_SIZE);
	PUSH_BE_U32(value, 34, finder_length);
	PUSH_BE_U32(value, 38, TC_AD_RFORK);
	PUSH_BE_U32(value, 42, resource_offset);
	PUSH_BE_U32(value, 46, resource_length);
	if (resource_length != 0) {
		memcpy(value + resource_offset, resource, resource_length);
	}
}

static void parse_bytes(const uint8_t *value,
			 size_t size,
			 struct tc_appledouble *ad,
			 int expected)
{
	FILE *file = tmpfile();
	struct stat st;

	CHECK(file != NULL);
	CHECK(write_all(fileno(file), value, size) == 0);
	CHECK(fstat(fileno(file), &st) == 0);
	CHECK(tc_parse_appledouble(fileno(file), &st, ad) == expected);
	fclose(file);
}

static void test_appledouble(void)
{
	uint8_t resource[32];
	uint8_t valid[82 + sizeof(resource)];
	uint8_t corrupt[sizeof(valid)];
	struct tc_appledouble ad = {0};

	memset(resource, 0x5a, sizeof(resource));
	make_appledouble(valid, sizeof(valid), AFP_FinderSize,
			 resource, sizeof(resource));
	parse_bytes(valid, sizeof(valid), &ad, 0);
	CHECK(ad.finderinfo.present && ad.finderinfo.offset == 50);
	CHECK(ad.finderinfo.length == AFP_FinderSize);
	CHECK(ad.resource.present && ad.resource.offset == 82);
	CHECK(ad.resource.length == sizeof(resource));
	free(ad.header);

	memcpy(corrupt, valid, sizeof(valid));
	PUSH_BE_U32(corrupt, 0, 0);
	parse_bytes(corrupt, sizeof(corrupt), &ad, 1);
	free(ad.header);

	memcpy(corrupt, valid, sizeof(valid));
	PUSH_BE_U32(corrupt, 46, UINT32_MAX);
	errno = 0;
	parse_bytes(corrupt, sizeof(corrupt), &ad, -1);
	CHECK(errno == EINVAL);
	free(ad.header);

	memcpy(corrupt, valid, sizeof(valid));
	PUSH_BE_U32(corrupt, 38, TC_AD_FINDERI);
	errno = 0;
	parse_bytes(corrupt, sizeof(corrupt), &ad, -1);
	CHECK(errno == EINVAL);
	free(ad.header);

	memcpy(corrupt, valid, sizeof(valid));
	PUSH_BE_U32(corrupt, 38, 3);
	parse_bytes(corrupt, sizeof(corrupt), &ad, 0);
	CHECK(ad.unsupported_entries);
	free(ad.header);
}

static void test_embedded_xattrs(void)
{
	const char name[] = "com.apple.metadata:_kMDItemUserTags";
	const uint8_t tag[] = {'r', 'e', 'd'};
	uint8_t value[256] = {0};
	struct tc_appledouble ad = {0};
	struct tc_migration migration = {
		.phase = TC_PHASE_COPY,
	};
	struct test_xattr *stored;
	size_t finder_offset = 50;
	size_t attr_header = finder_offset + AFP_FinderSize + 2;
	size_t attr_entry = attr_header + TC_AD_XATTR_HEADER_SIZE;
	size_t data_start = (attr_entry + TC_AD_XATTR_ENTRY_SIZE +
		strlen(name) + 1 + 3) & ~(size_t)3;
	size_t total_size = data_start + sizeof(tag);

	PUSH_BE_U32(value, 0, TC_AD_MAGIC);
	PUSH_BE_U32(value, 4, TC_AD_VERSION);
	memcpy(value + TC_AD_FILLER_OFFSET, TC_AD_OSX_FILLER, TC_AD_FILLER_SIZE);
	PUSH_BE_U16(value, 24, 2);
	PUSH_BE_U32(value, 26, TC_AD_FINDERI);
	PUSH_BE_U32(value, 30, finder_offset);
	PUSH_BE_U32(value, 34, total_size - finder_offset);
	PUSH_BE_U32(value, 38, TC_AD_RFORK);
	PUSH_BE_U32(value, 42, total_size);
	PUSH_BE_U32(value, 46, 0);
	value[finder_offset] = 0x44;
	PUSH_BE_U32(value, attr_header, TC_AD_XATTR_MAGIC);
	PUSH_BE_U32(value, attr_header + 8, total_size);
	PUSH_BE_U32(value, attr_header + 12, data_start);
	PUSH_BE_U32(value, attr_header + 16, sizeof(tag));
	PUSH_BE_U16(value, attr_header + 34, 1);
	PUSH_BE_U32(value, attr_entry, data_start);
	PUSH_BE_U32(value, attr_entry + 4, sizeof(tag));
	value[attr_entry + 10] = strlen(name) + 1;
	memcpy(value + attr_entry + TC_AD_XATTR_ENTRY_SIZE,
	       name, strlen(name) + 1);
	memcpy(value + data_start, tag, sizeof(tag));
	ad.header = value;
	ad.header_size = total_size;
	ad.finderinfo = (struct tc_ad_entry) {
		.present = true,
		.offset = finder_offset,
		.length = total_size - finder_offset,
	};

	reset_xattrs();
	CHECK(tc_migrate_appledouble_finderinfo(
		      &migration, 42, "object", &ad) == 0);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->size == AFP_FinderSize);
	CHECK(stored->value[0] == 0x44);
	CHECK(tc_migrate_appledouble_xattrs(
		      &migration, 42, "object", &ad) == 0);
	stored = find_xattr(name);
	CHECK(stored != NULL && stored->size == sizeof(tag));
	CHECK(memcmp(stored->value, tag, sizeof(tag)) == 0);

	migration.phase = TC_PHASE_CLEANUP;
	reset_xattrs();
	errno = 0;
	CHECK(tc_migrate_appledouble_xattrs(
		      &migration, 42, "object", &ad) == -1);
	CHECK(errno == EIO);
}

static void make_resource_tree(char root[PATH_MAX],
			       char base[PATH_MAX],
			       char sidecar[PATH_MAX],
			       char native[PATH_MAX])
{
	snprintf(root, PATH_MAX, "/tmp/tc-migrate-test.XXXXXX");
	CHECK(mkdtemp(scratch_path(root, PATH_MAX)) != NULL);
	snprintf(base, PATH_MAX, "%s/base", root);
	snprintf(sidecar, PATH_MAX, "%s/._base", root);
	snprintf(native, PATH_MAX, "%s/..namedfork/rsrc", base);
	CHECK(mkdir(base, 0700) == 0);
	{
		char namedfork[PATH_MAX];
		snprintf(namedfork, sizeof(namedfork), "%s/..namedfork", base);
		CHECK(mkdir(namedfork, 0700) == 0);
	}
}

static void remove_resource_tree(const char *root,
				 const char *base,
				 const char *sidecar,
				 const char *native)
{
	char namedfork[PATH_MAX];

	unlink(sidecar);
	unlink(native);
	snprintf(namedfork, sizeof(namedfork), "%s/..namedfork", base);
	rmdir(namedfork);
	rmdir(base);
	rmdir(root);
}

static void test_resource(void)
{
	char root[PATH_MAX], base[PATH_MAX], sidecar[PATH_MAX], native[PATH_MAX];
	uint8_t *resource = malloc(1024 * 1024);
	uint8_t *appledouble = malloc(82 + 1024 * 1024);
	struct tc_migration migration = {.phase = TC_PHASE_COPY};
	int sidecar_fd;
	int base_fd;
	struct stat st;

	CHECK(resource != NULL && appledouble != NULL);
	memset(resource, 0xa5, 1024 * 1024);
	make_appledouble(appledouble, 82 + 1024 * 1024, AFP_FinderSize,
			 resource, 1024 * 1024);
	make_resource_tree(root, base, sidecar, native);
	sidecar_fd = open(sidecar, O_WRONLY | O_CREAT | O_TRUNC, 0600);
	CHECK(sidecar_fd != -1);
	CHECK(write_all(sidecar_fd, appledouble, 82 + 1024 * 1024) == 0);
	close(sidecar_fd);
	base_fd = open(base, O_RDONLY);
	CHECK(base_fd != -1);
	reset_xattrs();
	/* A copy that reads back different fails as EIO, not with whatever
	 * errno an earlier call left. */
	{
		char log[512];
		int saved_stderr, capture_fd = stderr_capture_begin(&saved_stderr);

		corrupt_writes = true;
		errno = ENOENT;
		CHECK(tc_migrate_appledouble(&migration, base_fd, base) == -1);
		corrupt_writes = false;
		CHECK(errno == EIO);
		stderr_capture_end(capture_fd, saved_stderr, log, sizeof(log));
		CHECK(strstr(log, "resource verification failed path=") != NULL);
		CHECK(strstr(log, "error=Input/output error\n") != NULL);
		CHECK(strstr(log, "resource migration failed path=") != NULL);
	}
	CHECK(truncate(native, 0) == 0);
	reset_xattrs();
	progress_resets = 0;
	/* Interrupted and short reads of the sidecar still copy the whole fork. */
	interrupted_reads = 2; partial_reads = true;
	CHECK(tc_migrate_appledouble(&migration, base_fd, base) == 0);
	partial_reads = false;
	CHECK(progress_resets > 10);
	CHECK(stat(native, &st) == 0 && st.st_size == 1024 * 1024);
	CHECK(find_xattr(TC_RESOURCE_MARKER_XATTR) == NULL);
	CHECK(access(sidecar, F_OK) == 0);

	migration.phase = TC_PHASE_CLEANUP;
	/* A difference in the first chunk must not hide a later read failure. */
	{
		int native_fd = open(native, O_RDWR); CHECK(native_fd >= 0);
		CHECK(pwrite(native_fd, "B", 1, 0) == 1);
		CHECK(fstat(native_fd, &st) == 0);
		injected_read_inode = st.st_ino; injected_read_offset = TC_COPY_SIZE;
		CHECK(tc_migrate_appledouble(&migration, base_fd, base) == -1);
		CHECK(access(sidecar, F_OK) == 0);
		injected_read_inode = 0;
		CHECK(pwrite(native_fd, resource, 1024 * 1024, 0) == 1024 * 1024);
		close(native_fd);
		CHECK(stat(sidecar, &st) == 0);
		injected_read_inode = st.st_ino;
		CHECK(tc_migrate_appledouble(&migration, base_fd, base) == -1);
		CHECK(access(sidecar, F_OK) == 0);
		injected_read_inode = 0;
	}
	interrupted_reads = 2; partial_reads = true;
	CHECK(tc_migrate_appledouble(&migration, base_fd, base) == 0);
	partial_reads = false;
	CHECK(access(sidecar, F_OK) == -1 && errno == ENOENT);
	close(base_fd);
	remove_resource_tree(root, base, sidecar, native);
	free(resource);
	free(appledouble);
}

static void test_cleanup(void)
{
	uint8_t marker[16];
	struct tc_migration copy = {.phase = TC_PHASE_COPY};
	struct tc_migration cleanup = {.phase = TC_PHASE_CLEANUP};
	struct tc_migration keys = {0};
	struct tc_tdb_key key_storage[2] = {0};
	struct file_id first = {.devid = 1, .inode = 2};
	struct file_id missing = {.devid = 3, .inode = 4};
	const uint8_t value[] = {1, 2, 3};

	reset_xattrs();
	CHECK(tc_native_write_verified(
		      &copy, 42, "object", "com.apple.test",
		      value, sizeof(value), false) == 0);
	CHECK(tc_native_write_verified(
		      &cleanup, 42, "object", "com.apple.test",
		      value, sizeof(value), false) == 0);

	reset_xattrs();
	errno = 0;
	CHECK(tc_native_write_verified(
		      &cleanup, 42, "object", "com.apple.test",
		      value, sizeof(value), false) == -1);
	CHECK(errno == EIO);

	reset_xattrs();
	CHECK(tc_set_resource_marker(42, 12345) == 0);
	CHECK(tc_resource_marker_state(42, 12345) == 1);
	CHECK(tc_resource_marker_state(42, 1) == -1);
	CHECK(tc_remove_resource_marker(42) == 0);
	CHECK(tc_resource_marker_state(42, 12345) == 0);

	memcpy(marker, TC_RESOURCE_MARKER_MAGIC, 8);
	PUSH_BE_U64(marker, 8, 9);
	CHECK(test_migrate_syscall_377(
		      42, TC_RESOURCE_MARKER_XATTR,
		      marker, sizeof(marker), 0) == 0);
	CHECK(tc_resource_marker_state(42, 9) == 1);

	push_file_id_16(key_storage[0].data, &first);
	keys.tdb_keys = key_storage;
	keys.num_tdb_keys = ARRAY_SIZE(key_storage);
	CHECK(tc_mark_tdb_key(&keys, &first) == 1);
	CHECK(keys.counts.tdb_matched == 1 && key_storage[0].matched);
	CHECK(tc_mark_tdb_key(&keys, &first) == 1);
	CHECK(keys.counts.tdb_matched == 1);
	CHECK(tc_mark_tdb_key(&keys, &missing) == 0);

}

static void test_tdb_migration(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-migrate-tdb.XXXXXX";
	char object[96];
	char tdb_path[96];
	char orphan_path[96];
	struct db_context *db;
	struct stat st;
	struct file_id id;
	struct file_id orphan = {.devid = 0x1122, .inode = 0x3344};
	struct tc_migration copy = {
		.mem_ctx = frame,
		.legacy_metadata = "netatalk",
		.phase = TC_PHASE_COPY,
	};
	uint8_t stream_finder[AFP_FinderSize] = {0};
	uint8_t netatalk_finder[AFP_FinderSize] = {0};
	uint8_t afpinfo[AFP_INFO_SIZE + 1] = {0};
	uint8_t netatalk[82];
	const uint8_t tags[] = {'r', 'e', 'd', 0};
	const uint8_t acl[] = {1, 2, 3};
	const uint8_t windows_anchor[] = {'a', 'b', 1};
	const uint8_t windows_extent[] = {'c'};
	const uint8_t orphan_value[] = {9};
	struct test_xattr *stored;
	int fd;
	int rc;
	char *argv[] = {
		discard_const_p(char, "tc_xattr_hfs_migrate"),
		discard_const_p(char, "cleanup"),
		tdb_path,
		discard_const_p(char, "netatalk"),
		root,
		NULL,
	};

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(object, sizeof(object), "%s/object", root);
	snprintf(tdb_path, sizeof(tdb_path), "%s/xattr.tdb", root);
	snprintf(orphan_path, sizeof(orphan_path), "%s/orphan.tdb", root);
	fd = open(object, O_RDWR | O_CREAT | O_TRUNC, 0600);
	CHECK(fd != -1);
	CHECK(fstat(fd, &st) == 0);
	id = tc_file_id(&st);
	db = dbwrap_local_open(
		frame, tdb_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	copy.db = db;
	stream_finder[0] = 'S';
	netatalk_finder[0] = 'N';
	PUSH_BE_U32(afpinfo, 0, AFP_Signature);
	PUSH_BE_U32(afpinfo, 4, AFP_Version);
	memcpy(afpinfo + AFP_OFF_FinderInfo, stream_finder, AFP_FinderSize);
	afpinfo[AFP_INFO_SIZE] = 0;
	make_appledouble(netatalk, sizeof(netatalk), AFP_FinderSize, NULL, 0);
	memcpy(netatalk + 50, netatalk_finder, AFP_FinderSize);
	CHECK(xattr_tdb_setattr(
		      db, &id, TC_AFPINFO_XATTR,
		      afpinfo, sizeof(afpinfo), 0) == 0);
	CHECK(xattr_tdb_setattr(
		      db, &id, TC_NETATALK_META_XATTR,
		      netatalk, sizeof(netatalk), 0) == 0);
	CHECK(xattr_tdb_setattr(
		      db, &id,
		      "user.DosStream.com.apple.metadata:_kMDItemUserTags:$DATA",
		      tags, sizeof(tags), 0) == 0);
	CHECK(xattr_tdb_setattr(
		      db, &id, "security.NTACL", acl, sizeof(acl), 0) == 0);
	CHECK(xattr_tdb_setattr(
		      db, &id, "user.DosStream.windows:$DATA",
		      windows_anchor, sizeof(windows_anchor), 0) == 0);
	CHECK(xattr_tdb_setattr(
		      db, &id, "user.DosStreamExt.1.windows:$DATA",
		      windows_extent, sizeof(windows_extent), 0) == 0);
	CHECK(tc_collect_tdb_keys(&copy) == 0);
	CHECK(copy.counts.tdb_total == 1);
	reset_xattrs();
	/* Even malformed native FinderInfo is replaced by the valid TDB value. */
	CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR, "old", 3, 0) == 0);
	CHECK(tc_airport_fsetxattr(fd, "com.apple.metadata:_kMDItemUserTags",
				 "old", 3, 0) == 0);
	CHECK(tc_airport_fsetxattr(fd, "security.NTACL", "old", 3, 0) == 0);
	CHECK(tc_airport_fsetxattr(fd, "user.DosStream.windows:$DATA",
				 "old", 4, 0) == 0);
	CHECK(tc_migrate_tdb_record(&copy, fd, object, &st) == 0);
	CHECK(copy.counts.tdb_matched == 1 && copy.counts.tdb_records == 1);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->size == AFP_FinderSize);
	CHECK(stored->value[0] == 'N');
	stored = find_xattr("com.apple.metadata:_kMDItemUserTags");
	CHECK(stored != NULL && stored->size == sizeof(tags) - 1);
	CHECK(memcmp(stored->value, tags, sizeof(tags) - 1) == 0);
	stored = find_xattr("security.NTACL");
	CHECK(stored != NULL && stored->size == sizeof(acl));
	CHECK(memcmp(stored->value, acl, sizeof(acl)) == 0);
	stored = find_xattr("user.DosStream.windows:$DATA");
	CHECK(stored != NULL && stored->size == 4);
	CHECK(memcmp(stored->value, "abc\0", 4) == 0);

	/* TDB has no attribute timestamps: its selected representation replaces
	 * a conflicting native value during copy. Cleanup must reject disagreement
	 * rather than quietly retiring the source. */
	copy.legacy_metadata = "stream";
	copy.tdb_keys[0].matched = false;
	copy.counts.tdb_matched = 0;
	CHECK(tc_migrate_tdb_record(&copy, fd, object, &st) == 0);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->size == AFP_FinderSize);
	CHECK(stored->value[0] == 'S');

	/* The real program's cleanup pass must re-read the TDB, verify all native
	 * values, and remove it only after the sole key matches this object. */
	TALLOC_FREE(copy.db);
	argv[3] = discard_const_p(char, "stream");
	stored->value[0] = 'X';
	rc = tc_xattr_hfs_migrate_program_main(5, argv);
	CHECK(rc != 0 && access(tdb_path, F_OK) == 0);
	argv[1] = discard_const_p(char, "copy");
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->value[0] == 'S');
	argv[1] = discard_const_p(char, "cleanup");
	rc = tc_xattr_hfs_migrate_program_main(5, argv);
	CHECK(rc == 0);
	CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->value[0] == 'S');

	/* A key for a detached volume is not data loss: cleanup succeeds but keeps
	 * the dormant database for a later deploy with that disk attached. */
	db = dbwrap_local_open(
		frame, orphan_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(xattr_tdb_setattr(
		      db, &orphan, "com.apple.test",
		      orphan_value, sizeof(orphan_value), 0) == 0);
	TALLOC_FREE(db);
	argv[2] = orphan_path;
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(orphan_path, F_OK) == 0);

	close(fd);
	unlink(orphan_path);
	unlink(object);
	rmdir(root);
	TALLOC_FREE(frame);
}

/* The value ends at the first missing extent: an extent past the gap is not
 * part of what smbd reads. The cut is logged, and cleanup verifies the same
 * cut value, so the record completes and its database can retire. */
static void test_stream_cut(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-migrate-cut.XXXXXX";
	char object[PATH_MAX + 16], tdb_path[PATH_MAX + 16], log[512];
	struct stat st;
	struct file_id id;
	struct db_context *db;
	struct tc_migration m = {
		.mem_ctx = frame,
		.legacy_metadata = "stream",
		.phase = TC_PHASE_COPY,
	};
	const uint8_t anchor[] = {'a', 3}, first[] = {'b'}, third[] = {'d'};
	struct test_xattr *stored;
	int fd, capture_fd, saved_stderr;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(object, sizeof(object), "%s/object", root);
	snprintf(tdb_path, sizeof(tdb_path), "%s/xattr.tdb", root);
	fd = open(object, O_RDWR | O_CREAT | O_TRUNC, 0600);
	CHECK(fd != -1 && fstat(fd, &st) == 0);
	id = tc_file_id(&st);
	db = dbwrap_local_open(frame, tdb_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(xattr_tdb_setattr(db, &id, "user.DosStream.gap:$DATA", anchor, sizeof(anchor), 0) == 0);
	CHECK(xattr_tdb_setattr(db, &id, "user.DosStreamExt.1.gap:$DATA", first, sizeof(first), 0) == 0);
	CHECK(xattr_tdb_setattr(db, &id, "user.DosStreamExt.3.gap:$DATA", third, sizeof(third), 0) == 0);
	m.db = db;
	CHECK(tc_collect_tdb_keys(&m) == 0);
	reset_xattrs();

	capture_fd = stderr_capture_begin(&saved_stderr);
	CHECK(tc_migrate_tdb_record(&m, fd, object, &st) == 0);
	stderr_capture_end(capture_fd, saved_stderr, log, sizeof(log));
	CHECK(strstr(log, "stream cut at a missing extent path=") != NULL);
	CHECK(strstr(log, " name=user.DosStream.gap:$DATA extents=1 of 3\n") != NULL);
	stored = find_xattr("user.DosStream.gap:$DATA");
	CHECK(stored != NULL && stored->size == 3 && memcmp(stored->value, "ab\0", 3) == 0);

	m.phase = TC_PHASE_CLEANUP;
	m.tdb_keys[0].matched = false;
	m.counts.tdb_matched = 0;
	CHECK(tc_migrate_tdb_record(&m, fd, object, &st) == 0);
	CHECK(m.counts.tdb_matched == 1);
	stored = find_xattr("user.DosStream.gap:$DATA");
	CHECK(stored != NULL && stored->size == 3);

	close(fd);
	TALLOC_FREE(frame);
	unlink(object); unlink(tdb_path); rmdir(root);
}

static void test_errors(void)
{
	FILE *left = tmpfile();
	FILE *right = tmpfile();
	uint8_t value[32];
	uint8_t changed[32];
	char root[PATH_MAX], base[PATH_MAX], sidecar[PATH_MAX], native[PATH_MAX];
	uint8_t unsupported[82];
	struct tc_migration migration = {.phase = TC_PHASE_COPY};
	struct tc_skip_report skips = {0};
	int base_fd;
	int sidecar_fd;

	CHECK(left != NULL && right != NULL);
	memset(value, 1, sizeof(value));
	memset(changed, 2, sizeof(changed));
	CHECK(write_all(fileno(left), value, sizeof(value)) == 0);
	CHECK(write_all(fileno(right), value, sizeof(value)) == 0);
	CHECK(tc_verify_resource(
		      fileno(left), fileno(right), 0, sizeof(value)) == 0);
	CHECK(pwrite(fileno(right), changed, sizeof(changed), 0) == sizeof(changed));
	errno = 0;
	CHECK(tc_verify_resource(
		      fileno(left), fileno(right), 0, sizeof(value)) == 1);
	CHECK(ftruncate(fileno(right), sizeof(value) - 1) == 0);
	errno = 0;
	CHECK(tc_verify_resource(
		      fileno(left), fileno(right), 0, sizeof(value)) == 1);
	fclose(left);
	fclose(right);

	left = tmpfile();
	CHECK(left != NULL);
	CHECK(write_all(fileno(left), tc_empty_resourcefork,
			sizeof(tc_empty_resourcefork)) == 0);
	CHECK(tc_is_empty_resourcefork(
		      fileno(left), 0, sizeof(tc_empty_resourcefork)));
	fclose(left);

	make_appledouble(unsupported, sizeof(unsupported), AFP_FinderSize, NULL, 0);
	PUSH_BE_U32(unsupported, 38, 3);
	make_resource_tree(root, base, sidecar, native);
	sidecar_fd = open(sidecar, O_WRONLY | O_CREAT | O_TRUNC, 0600);
	CHECK(sidecar_fd != -1);
	CHECK(write_all(sidecar_fd, unsupported, sizeof(unsupported)) == 0);
	close(sidecar_fd);
	base_fd = open(base, O_RDONLY);
	CHECK(base_fd != -1);
	reset_xattrs();
	/* Entries this tool does not convert keep the ._ file, which no longer
	 * fails the walk; test_skips covers what is still migrated from it. */
	migration.skipped = &skips;
	CHECK(tc_migrate_appledouble(&migration, base_fd, base) == 0);
	CHECK(skips.by_reason[TC_SKIP_UNSUPPORTED] == 1 && skips.count == 1);
	CHECK(access(sidecar, F_OK) == 0);
	migration.skipped = NULL;
	TALLOC_FREE(skips.items[0].path);
	close(base_fd);
	/* A volume root must not consume a sibling /Volumes/._dkN file. */
	CHECK(tc_scan_root(&migration, base) == 0);
	CHECK(access(sidecar, F_OK) == 0);
	remove_resource_tree(root, base, sidecar, native);
}

static void test_resume(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-resume.XXXXXX";
	char object[128], tdb[128], absent[PATH_MAX] = "/tmp/tc-absent.XXXXXX";
	char absent_object[128], returned[128];
	struct stat st;
	/* A detached disk is another device. The unit test has only one, so
	 * the pending row carries a foreign devid; the same-device row of a
	 * deleted file would instead be a proven orphan (see test_orphans). */
	struct file_id id, orphan = {.devid = 123456, .inode = 654321}, returned_id;
	struct db_context *db;
	DATA_BLOB blob = data_blob_null;
	int fd;
	char *argv[] = {"migrate", "copy", tdb, "netatalk", root, NULL};

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	CHECK(mkdtemp(scratch_path(absent, sizeof(absent))) != NULL);
	snprintf(absent_object, sizeof(absent_object), "%s/object", absent);
	fd = open(absent_object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0);
	CHECK(fstat(fd, &st) == 0); returned_id = tc_file_id(&st); close(fd);
	snprintf(returned, sizeof(returned), "%s/returned", root);
	snprintf(object, sizeof(object), "%s/object", root);
	snprintf(tdb, sizeof(tdb), "%s/xattr.tdb", root);
	fd = open(object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0);
	CHECK(fstat(fd, &st) == 0); id = tc_file_id(&st);
	db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_CREAT | O_RDWR,
		0600, DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE); CHECK(db != NULL);
	CHECK(xattr_tdb_setattr(db, &id, "user.DosStream.windows:$DATA", "old", 4, 0) == 0);
	CHECK(xattr_tdb_setattr(db, &orphan, "com.apple.test", "missing", 7, 0) == 0);
	TALLOC_FREE(db); reset_xattrs();
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	argv[1] = "cleanup"; commit_error = true;
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) != 0);
	commit_error = false;
	db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDWR, 0,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE); CHECK(db != NULL);
	CHECK(xattr_tdb_getattr(db, frame, &id, "user.DosStream.windows:$DATA", &blob) == 4);
	TALLOC_FREE(db);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb, F_OK) == 0); /* missing disk is still pending */
	db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDWR, 0,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE); CHECK(db != NULL);
	CHECK(xattr_tdb_getattr(db, frame, &id, "user.DosStream.windows:$DATA", &blob) < 0);
	CHECK(xattr_tdb_getattr(db, frame, &orphan, "com.apple.test", &blob) == 7);
	TALLOC_FREE(db);
	CHECK(tc_airport_fsetxattr(fd, "user.DosStream.windows:$DATA", "new", 4, 0) == 0);
	argv[1] = "copy"; CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(memcmp(find_xattr("user.DosStream.windows:$DATA")->value, "new", 4) == 0);
	CHECK(tc_airport_fremovexattr(fd, "user.DosStream.windows:$DATA") == 0);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(find_xattr("user.DosStream.windows:$DATA") == NULL);
	/* The missing volume becomes visible in a later deploy's root scan. Its
	 * rows are keyed by the device it is attached at, so the returning
	 * disk's row is the real file id under the scanned root; the foreign
	 * row that stood in for it is retired the same way a re-attached disk
	 * would be found. */
	db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDWR, 0,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE); CHECK(db != NULL);
	CHECK(xattr_tdb_setattr(db, &returned_id, "com.apple.test", "missing", 7, 0) == 0);
	CHECK(xattr_tdb_removeattr(db, &orphan, "com.apple.test") == 0);
	TALLOC_FREE(db);
	CHECK(rename(absent, returned) == 0);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	argv[1] = "cleanup";
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb, F_OK) == -1 && errno == ENOENT);
	CHECK(memcmp(find_xattr("com.apple.test")->value, "missing", 7) == 0);
	snprintf(absent_object, sizeof(absent_object), "%s/object", returned);
	unlink(absent_object); rmdir(returned);
	close(fd); unlink(object); rmdir(root); TALLOC_FREE(frame);
}

static void test_tdb_collection_failures(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-migrate-collect.XXXXXX";
	char malformed_path[96];
	char allocation_path[96];
	uint8_t first_key[16] = {1};
	uint8_t second_key[16] = {2};
	uint8_t malformed_key[] = {3, 4, 5};
	uint8_t value[] = {6};
	struct db_context *db;
	char *argv[] = {
		discard_const_p(char, "tc_xattr_hfs_migrate"),
		discard_const_p(char, "cleanup"),
		malformed_path,
		discard_const_p(char, "stream"),
		root,
		NULL,
	};

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(malformed_path, sizeof(malformed_path), "%s/malformed.tdb", root);
	snprintf(allocation_path, sizeof(allocation_path), "%s/allocation.tdb", root);
	db = dbwrap_local_open(
		frame, malformed_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(NT_STATUS_IS_OK(dbwrap_store(
		db, (TDB_DATA){.dptr = first_key, .dsize = sizeof(first_key)},
		(TDB_DATA){.dptr = value, .dsize = sizeof(value)}, DBWRAP_REPLACE)));
	CHECK(NT_STATUS_IS_OK(dbwrap_store(
		db, (TDB_DATA){.dptr = malformed_key, .dsize = sizeof(malformed_key)},
		(TDB_DATA){.dptr = value, .dsize = sizeof(value)}, DBWRAP_REPLACE)));
	TALLOC_FREE(db);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 3);
	CHECK(access(malformed_path, F_OK) == 0);
	db = dbwrap_local_open(
		frame, malformed_path, 0, TDB_DEFAULT, O_RDONLY, 0,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(dbwrap_exists(
		db, (TDB_DATA){.dptr = first_key, .dsize = sizeof(first_key)}));
	CHECK(dbwrap_exists(
		db, (TDB_DATA){.dptr = malformed_key, .dsize = sizeof(malformed_key)}));
	TALLOC_FREE(db);

	db = dbwrap_local_open(
		frame, allocation_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(NT_STATUS_IS_OK(dbwrap_store(
		db, (TDB_DATA){.dptr = first_key, .dsize = sizeof(first_key)},
		(TDB_DATA){.dptr = value, .dsize = sizeof(value)}, DBWRAP_REPLACE)));
	CHECK(NT_STATUS_IS_OK(dbwrap_store(
		db, (TDB_DATA){.dptr = second_key, .dsize = sizeof(second_key)},
		(TDB_DATA){.dptr = value, .dsize = sizeof(value)}, DBWRAP_REPLACE)));
	TALLOC_FREE(db);
	argv[2] = allocation_path;
	/* The keys' one allocation, sized by counting first. */
	collection_allocations_before_failure = 0;
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 3);
	collection_allocations_before_failure = -1;
	CHECK(access(allocation_path, F_OK) == 0);
	db = dbwrap_local_open(
		frame, allocation_path, 0, TDB_DEFAULT, O_RDONLY, 0,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(dbwrap_exists(
		db, (TDB_DATA){.dptr = first_key, .dsize = sizeof(first_key)}));
	CHECK(dbwrap_exists(
		db, (TDB_DATA){.dptr = second_key, .dsize = sizeof(second_key)}));
	TALLOC_FREE(db);

	CHECK(unlink(malformed_path) == 0);
	CHECK(unlink(allocation_path) == 0);
	CHECK(rmdir(root) == 0);
	TALLOC_FREE(frame);
}

static void test_scan(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY};
	char root[PATH_MAX] = "/tmp/tc-scan.XXXXXX", dir[128], object[160];
	int fd, i;
	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	for (i = 0; i < 150; i++) {
		snprintf(object, sizeof(object), "%s/band-%d", root, i);
		fd = open(object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0); close(fd);
	}
	snprintf(dir, sizeof(dir), "%s/._ordinary", root); CHECK(mkdir(dir, 0700) == 0);
	snprintf(object, sizeof(object), "%s/object", dir);
	fd = open(object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0); close(fd);
	progress_resets = 0;
	CHECK(tc_scan_root(&m, root) == 0); CHECK(m.counts.entries == 153);
	CHECK(progress_resets >= 150);
	directory_read_error = true;
	CHECK(tc_scan_root(&m, root) == -1);
	directory_read_error = false;
	unlink(object); rmdir(dir);
	for (i = 0; i < 150; i++) {
		snprintf(object, sizeof(object), "%s/band-%d", root, i); unlink(object);
	}
	rmdir(root); TALLOC_FREE(frame);
}

static int read_stdout_capture(int (*call)(const char *), const char *argument,
			       char *buffer, size_t size)
{
	char capture[PATH_MAX] = "/tmp/tc-migrate-stdout.XXXXXX";
	int capture_fd = mkstemp(scratch_path(capture, sizeof(capture)));
	int saved = dup(STDOUT_FILENO);
	int rc;
	ssize_t got;

	CHECK(capture_fd != -1 && saved != -1);
	fflush(stdout);
	CHECK(dup2(capture_fd, STDOUT_FILENO) != -1);
	rc = call(argument);
	fflush(stdout);
	CHECK(dup2(saved, STDOUT_FILENO) != -1);
	close(saved);
	got = pread(capture_fd, buffer, size - 1, 0);
	CHECK(got >= 0);
	buffer[got] = '\0';
	close(capture_fd);
	unlink(capture);
	return rc;
}

static void test_fingerprint(void)
{
	char root[PATH_MAX] = "/tmp/tc-migrate-fingerprint.XXXXXX";
	char path[96];
	char expected[96];
	char output[96];
	const uint8_t content[] = {'t', 'd', 'b', 0, 255, 7};
	uint64_t hash = 0xcbf29ce484222325ULL;
	size_t i;
	int fd;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(path, sizeof(path), "%s/xattr.tdb", root);
	fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0600);
	CHECK(fd != -1);
	CHECK(write_all(fd, content, sizeof(content)) == 0);
	for (i = 0; i < sizeof(content); i++) {
		hash ^= content[i];
		hash *= 0x100000001b3ULL;
	}
	snprintf(expected, sizeof(expected), "fingerprint=%zu-%016" PRIx64 "\n",
		 sizeof(content), hash);
	CHECK(read_stdout_capture(tc_print_fingerprint, path, output, sizeof(output)) == 0);
	CHECK(strcmp(output, expected) == 0);

	/* The generation must move with any byte of the database. */
	CHECK(pwrite(fd, "T", 1, 0) == 1);
	CHECK(read_stdout_capture(tc_print_fingerprint, path, output, sizeof(output)) == 0);
	CHECK(strncmp(output, "fingerprint=6-", 14) == 0);
	CHECK(strcmp(output, expected) != 0);
	close(fd);

	unlink(path);
	errno = 0;
	CHECK(read_stdout_capture(tc_print_fingerprint, path, output, sizeof(output)) == -1);
	CHECK(output[0] == '\0');
	rmdir(root);
}

static void test_boundary(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY};
	char root[PATH_MAX] = "/tmp/tc-boundary.XXXXXX", object[128];
	struct stat st;
	int fd;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(object, sizeof(object), "%s/object", root);
	fd = open(object, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0);
	close(fd);
	CHECK(lstat(root, &st) == 0);
	/* An entry on a different device is a nested mount: skipped, not walked
	 * and not an error. The same walk on the right device visits both. */
	m.root_dev = (uint64_t)st.st_dev + 1;
	CHECK(tc_scan_path(&m, root, false, false) == 0);
	CHECK(m.counts.boundary_skipped == 1 && m.counts.entries == 0);
	CHECK(tc_scan_root(&m, root) == 0);
	CHECK(m.counts.boundary_skipped == 1 && m.counts.entries == 2);
	CHECK(m.num_complete_devs == 1 && m.complete_devs[0] == (uint64_t)st.st_dev);
	unlink(object);
	rmdir(root);
	TALLOC_FREE(frame);
}

static void write_orphan_rows(const char *tdb_path,
			      uint64_t devid,
			      uint64_t first_inode,
			      unsigned count,
			      uint64_t unresolved_devid)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct db_context *db;
	const uint8_t value[] = {9};
	unsigned i;

	db = dbwrap_local_open(
		frame, tdb_path, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
		DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	for (i = 0; i < count; i++) {
		struct file_id id = {.devid = devid, .inode = first_inode + i};
		CHECK(xattr_tdb_setattr(db, &id, "com.apple.test", value, sizeof(value), 0) == 0);
	}
	if (unresolved_devid != 0) {
		struct file_id id = {.devid = unresolved_devid, .inode = 0x3344};
		CHECK(xattr_tdb_setattr(db, &id, "com.apple.test", value, sizeof(value), 0) == 0);
	}
	TALLOC_FREE(db);
	TALLOC_FREE(frame);
}

static void test_orphans(void)
{
	char root[PATH_MAX] = "/tmp/tc-migrate-orphans.XXXXXX";
	char tdb_path[96];
	char first_slot[128];
	char second_slot[128];
	char object[96];
	struct stat st;
	uint64_t missing_inode;
	int fd;
	char *argv[] = {
		discard_const_p(char, "tc_xattr_hfs_migrate"),
		discard_const_p(char, "cleanup"),
		tdb_path,
		discard_const_p(char, "stream"),
		root,
		NULL,
	};

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(tdb_path, sizeof(tdb_path), "%s/xattr.tdb", root);
	snprintf(first_slot, sizeof(first_slot), "%s.orphaned.1", tdb_path);
	snprintf(second_slot, sizeof(second_slot), "%s.orphaned.2", tdb_path);
	snprintf(object, sizeof(object), "%s/object", root);
	fd = open(object, O_RDWR | O_CREAT | O_TRUNC, 0600);
	CHECK(fd != -1);
	CHECK(fstat(fd, &st) == 0);
	close(fd);
	/* Two rows on this device whose inodes no longer exist. The file just
	 * created is the only inode the walk can claim, so a far-away inode
	 * number is safely absent. */
	missing_inode = (uint64_t)st.st_ino + 0x10000000ULL;

	/* Every remaining row proven orphaned: the closed database moves to
	 * the first free slot instead of being deleted. */
	reset_xattrs();
	write_orphan_rows(tdb_path, st.st_dev, missing_inode, 2, 0);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
	CHECK(access(first_slot, F_OK) == 0);

	/* A second run never overwrites the first quarantine. */
	write_orphan_rows(tdb_path, st.st_dev, missing_inode, 1, 0);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
	CHECK(access(first_slot, F_OK) == 0);
	CHECK(access(second_slot, F_OK) == 0);
	CHECK(stat(first_slot, &st) == 0 && st.st_size > 0);

	/* One unresolved row (a device nobody walked) keeps the database live
	 * even when every other row is a proven orphan. */
	CHECK(lstat(root, &st) == 0);
	write_orphan_rows(tdb_path, st.st_dev, missing_inode, 1, 0x1122);
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb_path, F_OK) == 0);
	CHECK(access(second_slot, F_OK) == 0);
	CHECK(stat(tdb_path, &st) == 0);
	{
		char third_slot[128];
		snprintf(third_slot, sizeof(third_slot), "%s.orphaned.3", tdb_path);
		CHECK(access(third_slot, F_OK) == -1);
	}

	/* A walk that fails proves nothing: the rows stay unresolved and the
	 * database is untouched. */
	directory_read_error = true;
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 4);
	directory_read_error = false;
	CHECK(access(tdb_path, F_OK) == 0);
	unlink(tdb_path);

	/* Review 2 R10: a directory fsync failure after the rename is an error,
	 * not a durable success -- the data is at the slot, the run fails. */
	{
		char third_slot[128];
		snprintf(third_slot, sizeof(third_slot), "%s.orphaned.3", tdb_path);
		CHECK(lstat(root, &st) == 0);
		write_orphan_rows(tdb_path, st.st_dev, missing_inode, 1, 0);
		fsync_error = EIO;
		CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 4);
		fsync_error = 0;
		CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
		CHECK(access(third_slot, F_OK) == 0);
		unlink(third_slot);

		/* So is a directory fsync the filesystem refuses: HFS on both
		 * devices fsyncs directories, and nothing falls back to sync(2). */
		write_orphan_rows(tdb_path, st.st_dev, missing_inode, 1, 0);
		fsync_error = ENOTSUP;
		CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 4);
		fsync_error = 0;
		CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
		CHECK(access(third_slot, F_OK) == 0);
		unlink(third_slot);
	}

	unlink(first_slot);
	unlink(second_slot);
	unlink(object);
	rmdir(root);
}

/* Apple diskd can remove a mount while other disks remain. Completion is
 * volume-scoped; these cases exercise the real read-only TDB merge and coverage
 * logic with only the private native-xattr calls replaced by the hooks above. */
static void multi_source_line(FILE *input, unsigned index, const char *uuid,
                              const char *relative, const char *path)
{
    struct tc_source_stat st;
    CHECK(tc_source_stat_read(path, &st) == 0);
    fprintf(input, "S %u %s ", index, uuid);
    tc_hex_print(input, (const uint8_t *)relative, strlen(relative)); fprintf(input, " ");
    tc_hex_print(input, (const uint8_t *)path, strlen(path));
    fprintf(input, " stream %"PRIu64" %"PRIu64" %"PRIu64" %"PRId64" %ld %016"PRIx64"\n",
            st.dev, st.inode, st.size, st.mtime, st.nsec, st.hash);
}
static void multi_prepare(struct tc_multi *multi, TALLOC_CTX *ctx,
                          const char *root, const char *older, const char *newer)
{
    FILE *input = tmpfile();
    struct stat st;
    CHECK(input != NULL && stat(root, &st) == 0);
    memset(multi, 0, sizeof(*multi)); multi->ctx = ctx;
    fprintf(input, "TCMIGRATE1\n");
    multi_source_line(input, 0, "11111111-1111-1111-1111-111111111111", ".samba4/private/old.tdb", older);
    multi_source_line(input, 1, "22222222-2222-2222-2222-222222222222", ".samba4/private/new.tdb", newer);
    fprintf(input, "R 33333333-3333-3333-3333-333333333333 ");
    tc_hex_print(input, (const uint8_t *)root, strlen(root));
    fprintf(input, " %"PRIu64" %"PRIu64"\nE\n", (uint64_t)st.st_dev, (uint64_t)st.st_ino);
    rewind(input);
    CHECK(tc_multi_read(multi, input) == 0);
    fclose(input);
}
static void multi_value(const char *path, const struct file_id *id, const char *name, const void *value, size_t size)
{
    TALLOC_CTX *frame = talloc_stackframe();
    struct db_context *db = dbwrap_local_open(frame, path, 0, TDB_DEFAULT,
        O_RDWR | O_CREAT, 0600, DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
    CHECK(db != NULL);
    CHECK(xattr_tdb_setattr(db, id, name, value, size, 0) == 0);
    TALLOC_FREE(frame);
}
static void test_multi(void)
{
    TALLOC_CTX *frame = talloc_stackframe();
    char root[PATH_MAX] = "/tmp/tc-multi.XXXXXX", private_dir[128], old[160], newer[160], object[128], quarantine[192];
    struct tc_multi multi;
    struct tc_counts counts;
    struct stat st;
    struct file_id id;
    struct tc_source_stat before[2], after;
    struct timeval dates[2] = {{.tv_sec = 1234567890}, {.tv_sec = 1234567890}};
    const uint8_t low[] = {'l','o','w',0}, high[] = {'h','i',0}, extent_low[] = {'x'}, extent_high[] = {'y'};
    uint8_t anchor_low[] = {'a',1}, anchor_high[] = {'b',1};
    uint8_t finder[AFP_FinderSize] = {0x41};
    char log[512];
    int fd, capture_fd, saved_stderr;
    CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
    snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root); CHECK(mkdir(private_dir, 0700) == 0);
    snprintf(old, sizeof(old), "%s/old.tdb", private_dir);
    snprintf(newer, sizeof(newer), "%s/new.tdb", private_dir);
    snprintf(object, sizeof(object), "%s/object", root);
    fd = open(object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0 && fstat(fd, &st) == 0); close(fd);
    id = tc_file_id(&st);
    multi_value(old, &id, "com.apple.test", low, sizeof(low));
    multi_value(old, &id, "com.apple.unique", low, sizeof(low));
    multi_value(newer, &id, "com.apple.test", high, sizeof(high));
    multi_value(old, &id, "user.DosStream.sample:$DATA", anchor_low, sizeof(anchor_low));
    multi_value(old, &id, "user.DosStreamExt.1.sample:$DATA", extent_low, sizeof(extent_low));
    multi_value(newer, &id, "user.DosStream.sample:$DATA", anchor_high, sizeof(anchor_high));
    multi_value(newer, &id, "user.DosStreamExt.1.sample:$DATA", extent_high, sizeof(extent_high));
    multi_value(newer, &id, TC_FINDERINFO_XATTR, finder, sizeof(finder));
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	CHECK(tc_source_stat_read(old, &before[0]) == 0 && tc_source_stat_read(newer, &before[1]) == 0);
	progress_resets = 0;
	multi_prepare(&multi, frame, root, old, newer);
	CHECK(progress_resets >= 4); /* request records, hashing, and TDB keys */
    {
        struct tc_multi_source a = multi.sources[0], b = multi.sources[1];
        struct tc_multi_source *left = &a, *right = &b;
        CHECK(tc_rank_compare(&left, &right) < 0); /* UUID breaks equal timestamps. */
        memcpy(b.uuid, a.uuid, sizeof(b.uuid));
        CHECK(tc_rank_compare(&left, &right) > 0); /* Then bytewise payload path. */
        b.stat.nsec++;
        CHECK(tc_rank_compare(&left, &right) < 0); /* Preserve subsecond mtime. */
        a.stat.mtime++;
        CHECK(tc_rank_compare(&left, &right) > 0);
    }
    {
        struct tc_migration scan = {
            .mem_ctx = frame, .multi = &multi, .phase = TC_PHASE_COPY
        };
        reset_xattrs();
        progress_resets = 0;
        fd = open(object, O_RDONLY);
        CHECK(fd >= 0 && tc_multi_file(&scan, fd, object, &st, false) == 0);
        close(fd);
        /* Eight source names, four native writes, and file completion. */
        CHECK(progress_resets >= 13);
    }
    reset_xattrs();
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    CHECK(find_xattr("com.apple.test") != NULL && find_xattr("com.apple.test")->size == sizeof(high));
    CHECK(!memcmp(find_xattr("com.apple.test")->value, high, sizeof(high)));
    CHECK(find_xattr("com.apple.unique") != NULL);
    CHECK(find_xattr(TC_FINDERINFO_XATTR) != NULL && find_xattr(TC_FINDERINFO_XATTR)->value[0] == 0x41);
    CHECK(find_xattr("user.DosStream.sample:$DATA") != NULL);
    CHECK(find_xattr("user.DosStream.sample:$DATA")->size == 3);
    CHECK(!memcmp(find_xattr("user.DosStream.sample:$DATA")->value, "by\0", 3));
    CHECK(!multi.sources[0].coverage[0] && !multi.sources[1].coverage[0]);
    CHECK(tc_source_stat_read(old, &after) == 0 && tc_source_stat_same(&before[0], &after));
    CHECK(tc_source_stat_read(newer, &after) == 0 && tc_source_stat_same(&before[1], &after));
    /* Cleanup verifies the merged winner, never the superseded old value. A
     * flush failure cannot produce completion coverage or retire any source. */
    multi.phase = TC_PHASE_CLEANUP;
    fsync_error = EIO;
    CHECK(tc_multi_scan(&multi, &counts) == -1);
    CHECK(!multi.sources[0].coverage[0] && !multi.sources[1].coverage[0]);
    fsync_error = 0;
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    CHECK(multi.sources[0].coverage[0] == 1 && multi.sources[1].coverage[0] == 1);
    CHECK(tc_source_stat_read(old, &after) == 0 && tc_source_stat_same(&before[0], &after));
    CHECK(tc_source_stat_read(newer, &after) == 0 && tc_source_stat_same(&before[1], &after));
    /* Any unresolved source keeps the entire cohort active, regardless of its
     * rank, so surviving receipts cannot lose completed-volume coverage. */
    multi.sources[0].coverage[0] = 0;
    CHECK(tc_multi_retire(&multi) == 0);
    CHECK(access(old, F_OK) == 0 && access(newer, F_OK) == 0);
    multi.sources[0].coverage[0] = 1;
    multi.sources[1].coverage[0] = 0;
    CHECK(tc_multi_retire(&multi) == 0);
    CHECK(access(old, F_OK) == 0 && access(newer, F_OK) == 0);
    multi.sources[1].coverage[0] = 1;
    CHECK(tc_multi_retire(&multi) == 0);
    CHECK(access(old, F_OK) != 0 && access(newer, F_OK) != 0);
    TALLOC_FREE(frame);

    /* Whole-file mtime dominates UUID ties. No fragments from an older DB
     * may fill a missing extent in the selected newer logical value. */
    frame = talloc_stackframe();
    multi_value(old, &id, "com.apple.test", low, sizeof(low));
    multi_value(newer, &id, "com.apple.test", high, sizeof(high));
    dates[1].tv_sec++;
    CHECK(utimes(old, dates) == 0);
    dates[1].tv_sec--;
    CHECK(utimes(newer, dates) == 0);
    multi_prepare(&multi, frame, root, old, newer); reset_xattrs();
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    CHECK(!memcmp(find_xattr("com.apple.test")->value, low, sizeof(low)));
    /* A source changed after inspection invalidates the whole scan. */
    dates[1].tv_sec++;
    CHECK(utimes(newer, dates) == 0);
    CHECK(tc_multi_validate_sources(&multi) == -1);
    TALLOC_FREE(frame);
    unlink(old); unlink(newer);

    frame = talloc_stackframe();
    multi_value(old, &id, "user.DosStream.sample:$DATA", anchor_low, sizeof(anchor_low));
    multi_value(old, &id, "user.DosStreamExt.1.sample:$DATA", extent_low, sizeof(extent_low));
    multi_value(newer, &id, "user.DosStream.sample:$DATA", anchor_high, sizeof(anchor_high));
    CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
    multi_prepare(&multi, frame, root, old, newer); reset_xattrs();
    /* The newer value's missing extent ends it, as smbd's fgetxattr_multi()
     * reads it with 0035 (an interrupted write), and says so; the older
     * value's extent is not used. */
    capture_fd = stderr_capture_begin(&saved_stderr);
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    stderr_capture_end(capture_fd, saved_stderr, log, sizeof(log));
    CHECK(strstr(log, "stream cut at a missing extent path=") != NULL);
    CHECK(strstr(log, " name=user.DosStream.sample:$DATA extents=0 of 1\n") != NULL);
    CHECK(find_xattr("user.DosStream.sample:$DATA") != NULL);
    CHECK(find_xattr("user.DosStream.sample:$DATA")->size == 2);
    CHECK(find_xattr("user.DosStream.sample:$DATA")->value[0] == 'b');
    CHECK(find_xattr("user.DosStream.sample:$DATA")->value[1] == 0);
    CHECK(find_xattr("user.DosStreamExt.1.sample:$DATA") == NULL);
    CHECK(access(old, F_OK) == 0 && access(newer, F_OK) == 0);
    /* Cleanup verifies the same cut value, so both databases retire. */
    multi.phase = TC_PHASE_CLEANUP;
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    CHECK(tc_multi_retire(&multi) == 0);
    CHECK(access(old, F_OK) != 0 && access(newer, F_OK) != 0);
    TALLOC_FREE(frame); unlink(old); unlink(newer);

    frame = talloc_stackframe();
    write_orphan_rows(old, st.st_dev, (uint64_t)st.st_ino + 0x10000000ULL, 1, 0);
    multi_value(newer, &id, "com.apple.test", high, sizeof(high));
    CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
    multi_prepare(&multi, frame, root, old, newer); reset_xattrs();
    CHECK(tc_multi_scan(&multi, &counts) == 0);
    multi.phase = TC_PHASE_CLEANUP;
    CHECK(tc_multi_scan(&multi, &counts) == 0 && multi.sources[0].coverage[0] == 2);
    CHECK(tc_multi_retire(&multi) == 0);
    snprintf(quarantine, sizeof(quarantine), "%s.orphaned.1", old);
    CHECK(access(old, F_OK) != 0 && access(newer, F_OK) != 0 && access(quarantine, F_OK) == 0);
    CHECK(tc_source_stat_read(quarantine, &after) == 0 && tc_source_stat_same(&multi.sources[0].stat, &after));
    TALLOC_FREE(frame); unlink(quarantine);
    unlink(object); rmdir(private_dir); rmdir(root);
}

/* Issue 345: a value larger than one native HFS attribute (3,802 bytes) stays
 * in its legacy TDB row or AppleDouble file. Its record completes like a proven
 * orphan: never rescanned, and its database is quarantined, never deleted. */
static void oversized_stream(const char *db_path, const struct file_id *id,
			     const char *raw, size_t size, size_t fragment, uint8_t fill)
{
	size_t first = MIN(size, fragment), offset, extent = 1;
	uint8_t *data = malloc(size + 1);
	char name[256];

	CHECK(data != NULL);
	memset(data, fill, size + 1);
	/* The anchor holds the first fragment and then the extent count. */
	data[first] = size > first ? (size - first + fragment - 1) / fragment : 0;
	snprintf(name, sizeof(name), "user.DosStream.%s:$DATA", raw);
	multi_value(db_path, id, name, data, first + 1);
	memset(data, fill, size + 1);
	for (offset = first; offset < size; offset += fragment, extent++) {
		snprintf(name, sizeof(name), "user.DosStreamExt.%zu.%s:$DATA", extent, raw);
		multi_value(db_path, id, name, data, MIN(fragment, size - offset));
	}
	free(data);
}

static void hex_string(char *out, const void *bytes, size_t size)
{
	size_t i;

	for (i = 0; i < size; i++) {
		snprintf(out + 2 * i, 3, "%02x", ((const uint8_t *)bytes)[i]);
	}
	out[2 * size] = '\0';
}

static size_t make_embedded_appledouble(uint8_t *value, size_t capacity,
					const char *const *names, const uint32_t *sizes,
					uint8_t fill, unsigned count)
{
	size_t finder_offset = 50;
	size_t attr_header = finder_offset + AFP_FinderSize + 2;
	size_t entry = attr_header + TC_AD_XATTR_HEADER_SIZE, data_start, offset;
	size_t total, data_length = 0;
	unsigned i;

	for (i = 0; i < count; i++) {
		entry = (entry + 3) & ~(size_t)3;
		entry += TC_AD_XATTR_ENTRY_SIZE + strlen(names[i]) + 1;
		data_length += sizes[i];
	}
	data_start = (entry + 3) & ~(size_t)3;
	total = data_start + data_length;
	CHECK(total <= capacity);
	memset(value, 0, total);
	PUSH_BE_U32(value, 0, TC_AD_MAGIC);
	PUSH_BE_U32(value, 4, TC_AD_VERSION);
	memcpy(value + TC_AD_FILLER_OFFSET, TC_AD_OSX_FILLER, TC_AD_FILLER_SIZE);
	PUSH_BE_U16(value, 24, 2);
	PUSH_BE_U32(value, 26, TC_AD_FINDERI);
	PUSH_BE_U32(value, 30, finder_offset);
	PUSH_BE_U32(value, 34, total - finder_offset);
	PUSH_BE_U32(value, 38, TC_AD_RFORK);
	PUSH_BE_U32(value, 42, total);
	PUSH_BE_U32(value, 46, 0);
	value[finder_offset] = 0x44;
	PUSH_BE_U32(value, attr_header, TC_AD_XATTR_MAGIC);
	PUSH_BE_U32(value, attr_header + 8, total);
	PUSH_BE_U32(value, attr_header + 12, data_start);
	PUSH_BE_U32(value, attr_header + 16, data_length);
	PUSH_BE_U16(value, attr_header + 34, count);
	entry = attr_header + TC_AD_XATTR_HEADER_SIZE;
	offset = data_start;
	for (i = 0; i < count; i++) {
		entry = (entry + 3) & ~(size_t)3;
		PUSH_BE_U32(value, entry, offset);
		PUSH_BE_U32(value, entry + 4, sizes[i]);
		value[entry + 10] = strlen(names[i]) + 1;
		memcpy(value + entry + TC_AD_XATTR_ENTRY_SIZE, names[i], strlen(names[i]) + 1);
		memset(value + offset, fill, sizes[i]);
		offset += sizes[i];
		entry += TC_AD_XATTR_ENTRY_SIZE + strlen(names[i]) + 1;
	}
	return total;
}

static void write_file(const char *path, const void *value, size_t size)
{
	int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);

	CHECK(fd != -1);
	CHECK(write_all(fd, value, size) == 0);
	close(fd);
}

/* Each walk's "progress" lines, read back from stderr as deploy reads the log. */
static unsigned scan_progress_lines(struct tc_multi *multi, struct tc_counts *counts,
				    char *first, char *last, size_t size)
{
	FILE *log = tmpfile();
	char line[512];
	unsigned lines = 0;
	int saved, scanned;

	CHECK(log != NULL);
	fflush(stderr);
	saved = dup(2);
	CHECK(saved >= 0 && dup2(fileno(log), 2) == 2);
	scanned = tc_multi_scan(multi, counts);
	fflush(stderr);
	CHECK(dup2(saved, 2) == 2);
	close(saved);
	rewind(log);
	first[0] = last[0] = 0;
	while (fgets(line, sizeof(line), log) != NULL) {
		if (scanned != 0) {
			fputs(line, stderr);
		}
		if (strncmp(line, "progress ", 9) != 0) {
			continue;
		}
		if (lines++ == 0) {
			snprintf(first, size, "%s", line);
		}
		snprintf(last, size, "%s", line);
	}
	fclose(log);
	CHECK(scanned == 0);
	return lines;
}

static void test_multi_progress(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-progress.XXXXXX", private_dir[PATH_MAX + 16];
	char old[PATH_MAX + 32], newer[PATH_MAX + 32], object[PATH_MAX + 16];
	char first[512], last[512], expected[512];
	const uint8_t value[] = {'v', 0};
	struct tc_multi multi;
	struct tc_counts counts;
	struct stat st;
	struct file_id id;
	uint64_t matched;
	unsigned lines;
	int fd;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root);
	CHECK(mkdir(private_dir, 0700) == 0);
	snprintf(old, sizeof(old), "%s/old.tdb", private_dir);
	snprintf(newer, sizeof(newer), "%s/new.tdb", private_dir);
	snprintf(object, sizeof(object), "%s/object", root);
	fd = open(object, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0 && fstat(fd, &st) == 0);
	close(fd);
	id = tc_file_id(&st);
	multi_value(old, &id, "com.apple.old", value, sizeof(value));
	multi_value(newer, &id, "com.apple.new", value, sizeof(value));
	multi_prepare(&multi, frame, root, old, newer);

	/* Time stands still: only the lines at the walk's start and end. Cleanup
	 * then verifies the values this copy wrote. */
	reset_xattrs();
	migration_test_clock_step = 0;
	lines = scan_progress_lines(&multi, &counts, first, last, sizeof(first));
	CHECK(lines == 2);
	CHECK(!strcmp(first, "progress phase=copy volume=33333333-3333-3333-3333-333333333333"
			     " entries=0 matched=0 total=2\n"));
	/* The end of the walk reports its own counters: every entry it walked and
	 * the source records it found, out of all the sources hold. */
	matched = multi.sources[0].scan.counts.tdb_matched + multi.sources[1].scan.counts.tdb_matched;
	snprintf(expected, sizeof(expected), "progress phase=copy volume=33333333-3333-3333-3333-333333333333"
		 " entries=%"PRIu64" matched=%"PRIu64" total=2\n", counts.entries, matched);
	CHECK(counts.entries > 0 && matched > 0 && !strcmp(last, expected));

	/* Each entry's clock reading is past the interval: one line per entry. */
	migration_test_clock_step = TC_PROGRESS_INTERVAL_SECONDS;
	multi.phase = TC_PHASE_CLEANUP;
	lines = scan_progress_lines(&multi, &counts, first, last, sizeof(first));
	CHECK(lines == counts.entries + 2);
	CHECK(!strncmp(first, "progress phase=cleanup ", 23));

	/* Within the interval the walk stays quiet between those two lines. */
	migration_test_clock_step = 1;
	lines = scan_progress_lines(&multi, &counts, first, last, sizeof(first));
	CHECK(lines < counts.entries + 2);

	/* A clock stepping backwards counts as time passed, not as silence. */
	migration_test_clock_step = -3600;
	lines = scan_progress_lines(&multi, &counts, first, last, sizeof(first));
	CHECK(lines == counts.entries + 2);

	migration_test_clock_step = 0;
	TALLOC_FREE(frame);
	unlink(old); unlink(newer); unlink(object);
	rmdir(private_dir); rmdir(root);
}

static struct tc_multi *report_multi;
static struct tc_counts *report_counts;
static char report_output[64 * 1024];

static int print_multi_report(const char *unused)
{
	(void)unused;
	tc_multi_report(report_multi, report_counts);
	return 0;
}

static char **program_argv;

static int run_program_main(const char *unused)
{
	(void)unused;
	return tc_xattr_hfs_migrate_program_main(5, program_argv);
}

static uint8_t coverage_of(struct tc_multi_source *source, const struct file_id *id)
{
	uint8_t key[16];
	struct tc_tdb_key *entry;

	push_file_id_16(key, id);
	entry = tc_source_key(source, key);
	CHECK(entry != NULL);
	return source->coverage[entry - source->scan.tdb_keys];
}

static void test_oversized_record(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-oversized.XXXXXX", object[128], tdb[128], slot[160], alias[128];
	struct tc_oversized_report report = {.ctx = frame};
	struct tc_migration m = {
		.mem_ctx = frame, .legacy_metadata = "stream",
		.phase = TC_PHASE_COPY, .oversized = &report,
	};
	char *argv[] = {"migrate", "copy", tdb, "stream", root, NULL};
	uint8_t fits[3802], big[3803];
	const uint8_t tags[] = {'r', 'e', 'd', 0};
	struct test_xattr *stored;
	struct db_context *db;
	DATA_BLOB blob = data_blob_null;
	struct file_id id;
	struct stat st;
	int fd;

	memset(fits, 'u', sizeof(fits));
	memset(big, 'v', sizeof(big));
	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(object, sizeof(object), "%s/object", root);
	snprintf(tdb, sizeof(tdb), "%s/xattr.tdb", root);
	snprintf(slot, sizeof(slot), "%s.orphaned.1", tdb);
	fd = open(object, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0 && fstat(fd, &st) == 0);
	id = tc_file_id(&st);
	/* 3,802 bytes is the largest native value; the stream's trailing extent
	 * count is not part of it. One byte more stays in the TDB, as does the
	 * 12,979-byte sandbox-container value from the report, stored in 3,802-byte
	 * extents. Plain xattrs follow the same limit. */
	oversized_stream(tdb, &id, "com.apple.fits", 3802, 3802, 'f');
	oversized_stream(tdb, &id, "com.apple.over", 3803, 3803, 'o');
	oversized_stream(tdb, &id, "com.apple.data-container-personality", 12979, 3802, 'p');
	multi_value(tdb, &id, "user.fits", fits, sizeof(fits));
	multi_value(tdb, &id, "user.big", big, sizeof(big));
	multi_value(tdb, &id, "user.DosStream.com.apple.metadata:_kMDItemUserTags:$DATA", tags, sizeof(tags));

	m.db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
				 DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(m.db != NULL && tc_collect_tdb_keys(&m) == 0);
	reset_xattrs();
	CHECK(tc_migrate_tdb_record(&m, fd, object, &st) == 0);
	CHECK(m.counts.oversized_tdb == 3 && m.counts.oversized_appledouble == 0);
	stored = find_xattr("com.apple.fits");
	CHECK(stored != NULL && stored->size == 3802 && stored->value[3801] == 'f');
	stored = find_xattr("user.fits");
	CHECK(stored != NULL && stored->size == 3802);
	stored = find_xattr("com.apple.metadata:_kMDItemUserTags");
	CHECK(stored != NULL && stored->size == 3 && memcmp(stored->value, "red", 3) == 0);
	CHECK(find_xattr("com.apple.over") == NULL);
	CHECK(find_xattr("com.apple.data-container-personality") == NULL);
	CHECK(find_xattr("user.big") == NULL);
	CHECK(report.count == 3);
	CHECK(!strcmp(report.items[0].name, "com.apple.over") && report.items[0].size == 3803);
	CHECK(!strcmp(report.items[1].name, "com.apple.data-container-personality"));
	CHECK(report.items[1].size == 12979);
	CHECK(!strcmp(report.items[2].name, "user.big") && report.items[2].size == 3803);
	CHECK(!report.items[0].appledouble && !strcmp(report.items[0].path, object));
	/* Cleanup verifies everything that became native and nothing else. */
	m.phase = TC_PHASE_CLEANUP;
	CHECK(tc_migrate_tdb_record(&m, fd, object, &st) == 0);
	CHECK(m.counts.oversized_tdb == 6);
	TALLOC_FREE(m.db);

	/* The single-database program never deletes the kept row: it completes
	 * the database and quarantines it byte for byte. A hard link revisits the
	 * same row, whose three kept values still count once. */
	snprintf(alias, sizeof(alias), "%s/alias", root);
	CHECK(link(object, alias) == 0);
	reset_xattrs();
	program_argv = argv;
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " oversized_tdb=3 ") != NULL);
	CHECK(strstr(report_output, " tdb_kept=1 ") != NULL);
	argv[1] = "cleanup";
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " oversized_tdb=3 ") != NULL);
	CHECK(strstr(report_output, " tdb_quarantined=1 ") != NULL);
	CHECK(unlink(alias) == 0);
	CHECK(access(tdb, F_OK) == -1 && errno == ENOENT);
	db = dbwrap_local_open(frame, slot, 0, TDB_DEFAULT, O_RDONLY, 0,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(xattr_tdb_getattr(db, frame, &id,
		"user.DosStream.com.apple.data-container-personality:$DATA", &blob) == 3803);
	CHECK(xattr_tdb_getattr(db, frame, &id,
		"user.DosStreamExt.3.com.apple.data-container-personality:$DATA", &blob) == 12979 - 3 * 3802);
	CHECK(xattr_tdb_getattr(db, frame, &id, "user.big", &blob) == 3803);
	TALLOC_FREE(db);
	CHECK(unlink(slot) == 0);

	/* An unresolved row (a device nobody walked) still keeps the database live,
	 * with the kept row in it. */
	oversized_stream(tdb, &id, "com.apple.over", 3803, 3803, 'o');
	multi_value(tdb, &id, "user.DosStream.com.apple.metadata:_kMDItemUserTags:$DATA", tags, sizeof(tags));
	write_orphan_rows(tdb, 0, 0, 0, 0x1122);
	reset_xattrs();
	argv[1] = "copy";
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	argv[1] = "cleanup";
	CHECK(tc_xattr_hfs_migrate_program_main(5, argv) == 0);
	CHECK(access(tdb, F_OK) == 0 && access(slot, F_OK) == -1);
	db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(xattr_tdb_getattr(db, frame, &id, "user.DosStream.com.apple.over:$DATA", &blob) == 3804);
	TALLOC_FREE(db);

	close(fd);
	unlink(tdb); unlink(object); rmdir(root);
	TALLOC_FREE(frame);
}

static void test_oversized_appledouble(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-oversized-ad.XXXXXX", base[128], sidecar[128];
	struct tc_oversized_report report = {.ctx = frame};
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY, .oversized = &report};
	const char *const names[] = {"com.apple.tag", "com.apple.big"};
	uint32_t sizes[] = {3, 3803};
	uint8_t value[8192];
	size_t size;
	int fd;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(base, sizeof(base), "%s/base", root);
	snprintf(sidecar, sizeof(sidecar), "%s/._base", root);
	fd = open(base, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0);
	size = make_embedded_appledouble(value, sizeof(value), names, sizes, 'a', 2);
	write_file(sidecar, value, size);
	reset_xattrs();
	CHECK(tc_migrate_appledouble(&m, fd, base) == 0);
	CHECK(find_xattr("com.apple.tag") != NULL && find_xattr("com.apple.tag")->size == 3);
	CHECK(find_xattr(TC_FINDERINFO_XATTR) != NULL);
	CHECK(find_xattr("com.apple.big") == NULL);
	CHECK(m.counts.oversized_appledouble == 1 && m.counts.oversized_tdb == 0);
	CHECK(report.count == 1 && report.items[0].appledouble);
	CHECK(!strcmp(report.items[0].name, "com.apple.big") && report.items[0].size == 3803);
	/* Cleanup verifies the rest but keeps the only copy of the big value. */
	m.phase = TC_PHASE_CLEANUP;
	CHECK(tc_migrate_appledouble(&m, fd, base) == 0);
	CHECK(access(sidecar, F_OK) == 0);
	CHECK(m.counts.sidecars_kept == 1 && m.counts.sidecars_deleted == 0);

	/* At 3,802 bytes the value becomes native and the sidecar is retired. */
	sizes[1] = 3802;
	size = make_embedded_appledouble(value, sizeof(value), names, sizes, 'a', 2);
	write_file(sidecar, value, size);
	memset(&m.counts, 0, sizeof(m.counts));
	m.phase = TC_PHASE_COPY;
	reset_xattrs();
	CHECK(tc_migrate_appledouble(&m, fd, base) == 0);
	CHECK(find_xattr("com.apple.big") != NULL && find_xattr("com.apple.big")->size == 3802);
	m.phase = TC_PHASE_CLEANUP;
	CHECK(tc_migrate_appledouble(&m, fd, base) == 0);
	CHECK(access(sidecar, F_OK) == -1 && errno == ENOENT);
	CHECK(m.counts.oversized_appledouble == 0 && m.counts.sidecars_kept == 0);
	CHECK(m.counts.sidecars_deleted == 1);

	close(fd);
	unlink(base); rmdir(root);
	TALLOC_FREE(frame);
}

static void test_oversized_multi(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-oversized-multi.XXXXXX", private_dir[128], old[160], newer[160];
	char object[128], object2[128], object3[128], sidecar3[128], quarantine[192], path[160], alias[128];
	char expected[1024], key_hex[33], path_hex[256], name_hex[128];
	const char *const names[] = {"com.apple.tag", "com.apple.big"};
	const uint32_t sizes[] = {3, 5000};
	struct timeval dates[2] = {{.tv_sec = 1234567890}, {.tv_sec = 1234567890}};
	struct tc_source_stat before[2], after;
	struct tc_multi multi;
	struct tc_counts counts;
	struct file_id id, id2, id3;
	struct stat st;
	struct db_context *db;
	DATA_BLOB blob = data_blob_null;
	uint8_t key[16], value[8192];
	FILE *input;
	size_t size;
	int fd, i;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root);
	CHECK(mkdir(private_dir, 0700) == 0);
	snprintf(old, sizeof(old), "%s/old.tdb", private_dir);
	snprintf(newer, sizeof(newer), "%s/new.tdb", private_dir);
	snprintf(object, sizeof(object), "%s/object", root);
	snprintf(object2, sizeof(object2), "%s/object2", root);
	snprintf(object3, sizeof(object3), "%s/object3", root);
	snprintf(sidecar3, sizeof(sidecar3), "%s/._object3", root);
	fd = open(object, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0 && fstat(fd, &st) == 0); close(fd);
	id = tc_file_id(&st);
	fd = open(object2, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0 && fstat(fd, &st) == 0); close(fd);
	id2 = tc_file_id(&st);
	fd = open(object3, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0 && fstat(fd, &st) == 0); close(fd);
	id3 = tc_file_id(&st);
	/* object: both DBs, the newer one with a kept value. object2: an ordinary
	 * record, so the newer DB holds M and X rows. object3: an ordinary record
	 * whose kept value is in its ._ file, which never marks the TDB row. */
	oversized_stream(newer, &id, "com.apple.data-container-personality", 12979, 3802, 'p');
	multi_value(newer, &id, "com.apple.small", "s", 1);
	multi_value(old, &id, "com.apple.small", "s", 1);
	multi_value(newer, &id2, "com.apple.small", "s", 1);
	multi_value(newer, &id3, "com.apple.small", "s", 1);
	size = make_embedded_appledouble(value, sizeof(value), names, sizes, 'a', 2);
	write_file(sidecar3, value, size);
	/* A hard link to object revisits its record: counted and listed once. */
	snprintf(alias, sizeof(alias), "%s/alias", root);
	CHECK(link(object, alias) == 0);
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	CHECK(tc_source_stat_read(old, &before[0]) == 0 && tc_source_stat_read(newer, &before[1]) == 0);
	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(counts.oversized_tdb == 1 && counts.oversized_appledouble == 1);
	CHECK(multi.oversized.count == 2);
	CHECK(coverage_of(&multi.sources[1], &id) == 0);
	CHECK(find_xattr("com.apple.small") != NULL && find_xattr("com.apple.tag") != NULL);
	CHECK(find_xattr("com.apple.data-container-personality") == NULL);
	CHECK(find_xattr("com.apple.big") == NULL);
	multi.phase = TC_PHASE_CLEANUP;
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(multi.oversized.count == 2);
	CHECK(counts.oversized_tdb == 1 && counts.oversized_appledouble == 1);
	CHECK(coverage_of(&multi.sources[0], &id) == 3 && coverage_of(&multi.sources[1], &id) == 3);
	CHECK(coverage_of(&multi.sources[1], &id2) == 1 && coverage_of(&multi.sources[1], &id3) == 1);
	CHECK(access(sidecar3, F_OK) == 0 && counts.sidecars_kept == 1);

	/* The report carries X and the kept values for deploy to show. */
	report_multi = &multi; report_counts = &counts;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, "\"oversized\":{\"tdb\":1,\"appledouble\":1,\"folder_forks\":0,\"items\":[") != NULL);
	push_file_id_16(key, &id);
	hex_string(key_hex, key, sizeof(key));
	snprintf(expected, sizeof(expected), "[\"X\",\"%s\"]", key_hex);
	CHECK(strstr(report_output, expected) != NULL);
	push_file_id_16(key, &id2);
	hex_string(key_hex, key, sizeof(key));
	snprintf(expected, sizeof(expected), "[\"M\",\"%s\"]", key_hex);
	CHECK(strstr(report_output, expected) != NULL);
	/* Whichever link the walk reached first names the record. */
	hex_string(name_hex, "com.apple.data-container-personality", strlen("com.apple.data-container-personality"));
	hex_string(path_hex, object, strlen(object));
	snprintf(expected, sizeof(expected),
		 "{\"kind\":\"tdb\",\"reason\":\"size\",\"path_hex\":\"%s\",\"name_hex\":\"%s\",\"size\":12979}", path_hex, name_hex);
	if (strstr(report_output, expected) == NULL) {
		hex_string(path_hex, alias, strlen(alias));
		snprintf(expected, sizeof(expected),
			 "{\"kind\":\"tdb\",\"reason\":\"size\",\"path_hex\":\"%s\",\"name_hex\":\"%s\",\"size\":12979}", path_hex, name_hex);
	}
	CHECK(strstr(report_output, expected) != NULL);
	hex_string(path_hex, object3, strlen(object3));
	hex_string(name_hex, "com.apple.big", strlen("com.apple.big"));
	snprintf(expected, sizeof(expected),
		 "{\"kind\":\"appledouble\",\"reason\":\"size\",\"path_hex\":\"%s\",\"name_hex\":\"%s\",\"size\":5000}", path_hex, name_hex);
	CHECK(strstr(report_output, expected) != NULL);

	/* X completes like O: both DBs are quarantined unchanged, never deleted,
	 * including the newer one that holds only M and X rows. */
	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].retired == 2 && multi.sources[1].retired == 2);
	CHECK(access(old, F_OK) != 0 && access(newer, F_OK) != 0);
	snprintf(quarantine, sizeof(quarantine), "%s.orphaned.1", old);
	CHECK(tc_source_stat_read(quarantine, &after) == 0 && tc_source_stat_same(&before[0], &after));
	CHECK(unlink(quarantine) == 0);
	snprintf(quarantine, sizeof(quarantine), "%s.orphaned.1", newer);
	CHECK(tc_source_stat_read(quarantine, &after) == 0 && tc_source_stat_same(&before[1], &after));
	db = dbwrap_local_open(frame, quarantine, 0, TDB_DEFAULT, O_RDONLY, 0,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL);
	CHECK(xattr_tdb_getattr(db, frame, &id,
		"user.DosStream.com.apple.data-container-personality:$DATA", &blob) == 3803);
	TALLOC_FREE(db);
	CHECK(unlink(quarantine) == 0);
	TALLOC_FREE(frame);

	/* A later deploy replays X from its receipt; an unknown kind is refused. */
	frame = talloc_stackframe();
	multi_value(old, &id, "com.apple.small", "s", 1);
	multi_value(newer, &id, "com.apple.small", "s", 1);
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	push_file_id_16(key, &id);
	hex_string(key_hex, key, sizeof(key));
	for (i = 0; i < 2; i++) {
		input = tmpfile();
		CHECK(input != NULL);
		fprintf(input, "TCMIGRATE1\n");
		multi_source_line(input, 0, "11111111-1111-1111-1111-111111111111", ".samba4/private/old.tdb", old);
		multi_source_line(input, 1, "22222222-2222-2222-2222-222222222222", ".samba4/private/new.tdb", newer);
		fprintf(input, "K 0 %s %s\nE\n", i == 0 ? "X" : "Z", key_hex);
		rewind(input);
		memset(&multi, 0, sizeof(multi)); multi.ctx = frame; multi.retire = true;
		errno = 0;
		if (i == 0) {
			CHECK(tc_multi_read(&multi, input) == 0);
			CHECK(coverage_of(&multi.sources[0], &id) == 3);
		} else {
			CHECK(tc_multi_read(&multi, input) == -1 && errno == EINVAL);
		}
		fclose(input);
	}
	TALLOC_FREE(frame);
	unlink(old); unlink(newer);

	/* The report lists at most 50 kept values but counts all of them. */
	frame = talloc_stackframe();
	multi_value(old, &id, "com.apple.small", "s", 1);
	for (i = 0; i < 51; i++) {
		snprintf(path, sizeof(path), "%s/many-%d", root, i);
		fd = open(path, O_CREAT | O_RDWR, 0600); CHECK(fd >= 0 && fstat(fd, &st) == 0); close(fd);
		id2 = tc_file_id(&st);
		oversized_stream(newer, &id2, "com.apple.over", 3803, 3803, 'o');
	}
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(counts.oversized_tdb == 51 && multi.oversized.count == TC_OVERSIZED_REPORT_MAX);
	report_multi = &multi; report_counts = &counts;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, "\"oversized\":{\"tdb\":51,\"appledouble\":1,") != NULL);
	{
		const char *cursor = report_output;
		unsigned items = 0;
		while ((cursor = strstr(cursor, "\"kind\":")) != NULL) {
			items++;
			cursor++;
		}
		CHECK(items == TC_OVERSIZED_REPORT_MAX);
	}
	TALLOC_FREE(frame);
	for (i = 0; i < 51; i++) {
		snprintf(path, sizeof(path), "%s/many-%d", root, i);
		unlink(path);
	}
	unlink(old); unlink(newer);

	/* Other damage still stops the volume: an anchor claiming 35 extents. */
	frame = talloc_stackframe();
	multi_value(old, &id, "com.apple.small", "s", 1);
	{
		const uint8_t anchor[] = {'a', TC_HFS_STREAM_XATTRS};
		multi_value(newer, &id, "user.DosStream.com.apple.huge:$DATA", anchor, sizeof(anchor));
	}
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == -1);
	CHECK(access(old, F_OK) == 0 && access(newer, F_OK) == 0);
	TALLOC_FREE(frame);
	unlink(old); unlink(newer);

	unlink(sidecar3); unlink(alias); unlink(object); unlink(object2); unlink(object3);
	rmdir(private_dir); rmdir(root);
}

static void test_long_sidecar_names(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-long-names.XXXXXX", name[256], path[PATH_MAX];
	char *too_long = malloc(PATH_MAX);
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY};
	size_t used;
	int fd, root_fd;

	CHECK(too_long != NULL && mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	/* HFS, like Linux, allows a 255-byte name, and "._" makes its sidecar
	 * name 257 bytes, which open() refuses with ENAMETOOLONG. No such
	 * sidecar can exist, so the file simply has none (v3.1.1 telemetry:
	 * these names failed the whole migration). */
	memset(name, 'a', 255);
	name[255] = '\0';
	snprintf(path, sizeof(path), "%s/%s", root, name);
	fd = open(path, O_CREAT | O_RDWR, 0600);
	CHECK(fd >= 0);
	reset_xattrs();
	CHECK(tc_migrate_appledouble(&m, fd, path) == 0);
	m.phase = TC_PHASE_CLEANUP;
	CHECK(tc_migrate_appledouble(&m, fd, path) == 0);
	CHECK(m.counts.sidecars_seen == 0 && m.counts.sidecars_deleted == 0);
	close(fd);
	m.phase = TC_PHASE_COPY;
	CHECK(tc_scan_root(&m, root) == 0);
	CHECK(m.counts.entries == 2);

	/* A path over PATH_MAX could hide a real sidecar, so that stays an
	 * error: components stay short, only the whole path is too long. */
	used = (size_t)snprintf(too_long, PATH_MAX, "%s", root);
	while (used + 101 < PATH_MAX - 1) {
		too_long[used++] = '/';
		memset(too_long + used, 'd', 100);
		used += 100;
	}
	memset(too_long + used, 'e', PATH_MAX - 1 - used);
	too_long[PATH_MAX - 1] = '\0';
	root_fd = open(root, O_RDONLY);
	CHECK(root_fd >= 0);
	CHECK(tc_migrate_appledouble(&m, root_fd, too_long) == -1);
	close(root_fd);

	unlink(path);
	rmdir(root);
	free(too_long);
	TALLOC_FREE(frame);
}

static void test_folder_fork_single(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-folder-fork.XXXXXX", folder[128], sidecar[128], native[160], tdb[128];
	struct tc_oversized_report report = {.ctx = frame}, tdb_report = {.ctx = frame};
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY, .oversized = &report};
	struct tc_migration t = {
		.mem_ctx = frame, .legacy_metadata = "stream",
		.phase = TC_PHASE_COPY, .oversized = &tdb_report,
	};
	uint8_t resource[64], value[82 + sizeof(resource)];
	struct file_id id;
	struct stat st;
	int fd;

	memset(resource, 0xa5, sizeof(resource));
	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(folder, sizeof(folder), "%s/pass.txt.rtfd", root);
	snprintf(sidecar, sizeof(sidecar), "%s/._pass.txt.rtfd", root);
	snprintf(native, sizeof(native), "%s/..namedfork/rsrc", folder);
	CHECK(mkdir(folder, 0700) == 0);
	make_appledouble(value, sizeof(value), AFP_FinderSize, resource, sizeof(resource));
	write_file(sidecar, value, sizeof(value));
	fd = open(folder, O_RDONLY);
	CHECK(fd >= 0 && fstat(fd, &st) == 0);
	test_folder_inode = st.st_ino;

	/* An HFS folder has no resource fork (Apple's kernel: ENOENT for
	 * ..namedfork/rsrc, EPERM for the attribute). The ._ file keeps it as
	 * the only copy, nothing is created, and the migration succeeds. */
	reset_xattrs();
	CHECK(tc_migrate_appledouble(&m, fd, folder) == 0);
	CHECK(access(native, F_OK) == -1 && errno == ENOENT);
	CHECK(m.counts.resources_written == 0 && m.counts.sidecars_seen == 1);
	CHECK(m.counts.oversized_appledouble == 1 && m.counts.folder_forks_appledouble == 1);
	CHECK(m.counts.oversized_tdb == 0 && m.counts.folder_forks_tdb == 0);
	CHECK(report.count == 1 && report.items[0].appledouble && report.items[0].folder_fork);
	CHECK(!strcmp(report.items[0].name, TC_RESOURCEFORK_XATTR));
	CHECK(report.items[0].size == sizeof(resource) && !strcmp(report.items[0].path, folder));
	m.phase = TC_PHASE_CLEANUP;
	CHECK(tc_migrate_appledouble(&m, fd, folder) == 0);
	CHECK(access(sidecar, F_OK) == 0);
	CHECK(m.counts.sidecars_kept == 1 && m.counts.sidecars_deleted == 0);

	/* A fork in the Samba database, as a plain value or as its stream, stays
	 * in its row too, which keeps the row and quarantines the database. An
	 * empty fork holds nothing and is simply not written. */
	snprintf(tdb, sizeof(tdb), "%s/xattr.tdb", root);
	id = tc_file_id(&st);
	multi_value(tdb, &id, TC_RESOURCEFORK_XATTR, resource, 10);
	oversized_stream(tdb, &id, "com.apple.ResourceFork", 20, 3802, 'r');
	multi_value(tdb, &id, "com.apple.small", "s", 1);
	t.db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
				 DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(t.db != NULL && tc_collect_tdb_keys(&t) == 0);
	reset_xattrs();
	CHECK(tc_migrate_tdb_record(&t, fd, folder, &st) == 0);
	CHECK(find_xattr(TC_RESOURCEFORK_XATTR) == NULL);
	CHECK(find_xattr("com.apple.small") != NULL);
	CHECK(t.counts.oversized_tdb == 2 && t.counts.folder_forks_tdb == 2);
	CHECK(tdb_report.count == 2);
	CHECK(!tdb_report.items[0].appledouble && tdb_report.items[0].folder_fork);
	CHECK(tdb_report.items[0].size + tdb_report.items[1].size == 30);
	TALLOC_FREE(t.db);
	unlink(tdb);
	multi_value(tdb, &id, TC_RESOURCEFORK_XATTR, "", 0);
	memset(&t.counts, 0, sizeof(t.counts));
	t.db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
				 DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(t.db != NULL && tc_collect_tdb_keys(&t) == 0);
	reset_xattrs();
	CHECK(tc_migrate_tdb_record(&t, fd, folder, &st) == 0);
	CHECK(t.counts.oversized_tdb == 0 && t.counts.folder_forks_tdb == 0);
	CHECK(find_xattr(TC_RESOURCEFORK_XATTR) == NULL);
	TALLOC_FREE(t.db);

	test_folder_inode = 0;
	close(fd);
	unlink(tdb); unlink(sidecar); rmdir(folder); rmdir(root);
	TALLOC_FREE(frame);
}

static void test_folder_fork_report(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-folder-multi.XXXXXX", private_dir[128], old[160], newer[160];
	char folder[128], sidecar[128], expected[512], path_hex[256], name_hex[64];
	struct timeval dates[2] = {{.tv_sec = 1234567890}, {.tv_sec = 1234567890}};
	struct tc_multi multi;
	struct tc_counts counts;
	struct file_id id;
	struct stat st;
	uint8_t resource[64], value[82 + sizeof(resource)];

	memset(resource, 0x5a, sizeof(resource));
	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root);
	CHECK(mkdir(private_dir, 0700) == 0);
	snprintf(old, sizeof(old), "%s/old.tdb", private_dir);
	snprintf(newer, sizeof(newer), "%s/new.tdb", private_dir);
	snprintf(folder, sizeof(folder), "%s/pass.txt.rtfd", root);
	snprintf(sidecar, sizeof(sidecar), "%s/._pass.txt.rtfd", root);
	CHECK(mkdir(folder, 0700) == 0 && stat(folder, &st) == 0);
	id = tc_file_id(&st);
	multi_value(old, &id, "com.apple.small", "s", 1);
	multi_value(newer, &id, "com.apple.small", "s", 1);
	make_appledouble(value, sizeof(value), AFP_FinderSize, resource, sizeof(resource));
	write_file(sidecar, value, sizeof(value));
	test_folder_inode = st.st_ino;
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(counts.oversized_appledouble == 1 && counts.folder_forks_appledouble == 1);
	multi.phase = TC_PHASE_CLEANUP;
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	/* The ._ file, not the database, keeps the fork: the row is plain M. */
	CHECK(access(sidecar, F_OK) == 0 && counts.sidecars_kept == 1);
	CHECK(coverage_of(&multi.sources[1], &id) == 1);

	/* Deploy reads why each value was kept. */
	report_multi = &multi; report_counts = &counts;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output,
		      "\"oversized\":{\"tdb\":0,\"appledouble\":1,\"folder_forks\":1,\"items\":[") != NULL);
	hex_string(path_hex, folder, strlen(folder));
	hex_string(name_hex, TC_RESOURCEFORK_XATTR, strlen(TC_RESOURCEFORK_XATTR));
	snprintf(expected, sizeof(expected),
		 "{\"kind\":\"appledouble\",\"reason\":\"folder_fork\",\"path_hex\":\"%s\",\"name_hex\":\"%s\",\"size\":64}",
		 path_hex, name_hex);
	CHECK(strstr(report_output, expected) != NULL);

	test_folder_inode = 0;
	unlink(sidecar); rmdir(folder);
	unlink(old); unlink(newer); rmdir(private_dir); rmdir(root);
	TALLOC_FREE(frame);
}

static void test_folder_forks(void)
{
	test_folder_fork_single();
	test_folder_fork_report();
}

/* A lone retained database drops its verified rows while its retirement is
 * deferred, so a lost receipt cannot replay them over later native edits.
 * Retire needs no walk: the rows' kinds come from the receipt's K lines, so
 * these rows carry made-up device numbers. */
#define DROP_DEV 0x51ULL
#define DROP_ABSENT_DEV 0x52ULL
#define DROP_UUID "11111111-1111-1111-1111-111111111111"

static void drop_key_hex(char out[33], uint64_t dev, uint64_t inode)
{
	struct file_id id = {.devid = dev, .inode = inode};
	uint8_t key[16];

	push_file_id_16(key, &id);
	hex_string(out, key, sizeof(key));
}

/* The retire request deploy sends: one source, an optional D, then K lines
 * for M rows at inodes [100, 100 + verified), O rows at 5000 and 5001 and an
 * X row at 9000. Returns tc_multi_read's result. */
static int drop_request(struct tc_multi *multi, TALLOC_CTX *ctx, const char *tdb,
			bool drop, unsigned verified, bool orphans)
{
	FILE *input = tmpfile();
	char key_hex[33];
	unsigned i;
	int result;

	CHECK(input != NULL);
	fprintf(input, "TCMIGRATE1\n");
	multi_source_line(input, 0, DROP_UUID, ".samba4/private/xattr.tdb", tdb);
	if (drop) fprintf(input, "D\n");
	for (i = 0; i < verified; i++) {
		drop_key_hex(key_hex, DROP_DEV, 100 + i);
		fprintf(input, "K 0 M %s\n", key_hex);
	}
	if (orphans) {
		for (i = 0; i < 2; i++) {
			drop_key_hex(key_hex, DROP_DEV, 5000 + i);
			fprintf(input, "K 0 O %s\n", key_hex);
		}
		drop_key_hex(key_hex, DROP_DEV, 9000);
		fprintf(input, "K 0 X %s\n", key_hex);
	}
	fprintf(input, "E\n");
	rewind(input);
	memset(multi, 0, sizeof(*multi));
	multi->ctx = ctx;
	multi->retire = true;
	errno = 0;
	result = tc_multi_read(multi, input);
	fclose(input);
	return result;
}

/* verified M rows, the O and X rows, and (unless absent is 0) one row of a
 * disk that is not attached, which keeps retirement deferred. */
static void drop_rows(const char *tdb, unsigned verified, uint64_t absent)
{
	struct timeval dates[2] = {{.tv_sec = 1234567890}, {.tv_sec = 1234567890}};

	unlink(tdb);
	write_orphan_rows(tdb, DROP_DEV, 100, verified, absent);
	write_orphan_rows(tdb, DROP_DEV, 5000, 2, 0);
	multi_value(tdb, &(struct file_id){.devid = DROP_DEV, .inode = 9000},
		    "com.apple.kept", "k", 1);
	CHECK(utimes(tdb, dates) == 0);
}

/* How many of the rows at inodes [first, first + count) the database holds. */
static unsigned drop_present(const char *tdb, uint64_t dev, uint64_t first, unsigned count)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct db_context *db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
						  DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	unsigned i, present = 0;

	CHECK(db != NULL);
	for (i = 0; i < count; i++) {
		struct file_id id = {.devid = dev, .inode = first + i};
		uint8_t key[16];

		push_file_id_16(key, &id);
		present += dbwrap_exists(db, (TDB_DATA){.dptr = key, .dsize = sizeof(key)});
	}
	TALLOC_FREE(frame);
	return present;
}

static int inspect_source(const char *path)
{
	return tc_multi_inspect(path, false);
}

static void test_drop_verified(void)
{
	TALLOC_CTX *frame;
	char root[PATH_MAX] = "/tmp/tc-drop-verified.XXXXXX", private_dir[PATH_MAX];
	char tdb[PATH_MAX], other[PATH_MAX], slot1[PATH_MAX + 16], slot2[PATH_MAX + 16];
	char expected[256], backup_hex[2 * (PATH_MAX + 16) + 1];
	struct tc_source_stat before, after;
	struct tc_counts counts = {0};
	struct tc_multi multi;
	size_t k, unverified;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root);
	CHECK(mkdir(private_dir, 0700) == 0);
	snprintf(tdb, sizeof(tdb), "%s/xattr.tdb", private_dir);
	snprintf(other, sizeof(other), "%s/other.tdb", private_dir);
	snprintf(slot1, sizeof(slot1), "%s.orphaned.1", tdb);
	snprintf(slot2, sizeof(slot2), "%s.orphaned.2", tdb);

	/* Deferred with D: the verified rows go, everything else stays, and the
	 * unchanged file was copied to the first quarantine slot beforehand. */
	drop_rows(tdb, 3, DROP_ABSENT_DEV);
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 3, true) == 0);
	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].retired == 0 && multi.sources[0].deleted == 3);
	CHECK(multi.backup != NULL && strcmp(multi.backup, slot1) == 0);
	for (k = 0; k < multi.sources[0].scan.num_tdb_keys; k++) CHECK(multi.sources[0].coverage[k] != 1);
	report_multi = &multi; report_counts = &counts;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	hex_string(backup_hex, slot1, strlen(slot1));
	snprintf(expected, sizeof(expected), "\"backup_hex\":\"%.64s", backup_hex);
	CHECK(strstr(report_output, expected) != NULL);
	CHECK(strstr(report_output, "\"retired\":0,\"deleted\":3,") != NULL);
	CHECK(strstr(report_output, "[\"M\",") == NULL && strstr(report_output, "[\"O\",") != NULL);
	TALLOC_FREE(frame);
	CHECK(access(tdb, F_OK) == 0);
	CHECK(drop_present(tdb, DROP_DEV, 100, 3) == 0);
	CHECK(drop_present(tdb, DROP_DEV, 5000, 2) == 2 && drop_present(tdb, DROP_DEV, 9000, 1) == 1);
	CHECK(drop_present(tdb, DROP_ABSENT_DEV, 0x3344, 1) == 1);
	CHECK(tc_source_stat_read(slot1, &after) == 0);
	CHECK(after.size == before.size && after.hash == before.hash);
	CHECK(drop_present(slot1, DROP_DEV, 100, 3) == 3);

	/* The next deploy names no dropped key: nothing is left to drop, so
	 * neither the database nor the slots change. */
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 0, true) == 0);
	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].deleted == 0 && multi.backup == NULL);
	report_multi = &multi;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, "backup_hex") == NULL && strstr(report_output, "\"deleted\":0,") != NULL);
	TALLOC_FREE(frame);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));
	CHECK(access(slot2, F_OK) == -1 && errno == ENOENT);
	/* A key that is no longer in the database is not a valid K line. */
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 1, false) == -1 && errno == EINVAL);
	TALLOC_FREE(frame);
	unlink(slot1);

	/* Without D a deferred retire changes nothing, as before. */
	drop_rows(tdb, 3, DROP_ABSENT_DEV);
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, false, 3, true) == 0);
	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].retired == 0 && multi.sources[0].deleted == 0 && multi.backup == NULL);
	TALLOC_FREE(frame);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));
	CHECK(access(slot1, F_OK) == -1 && errno == ENOENT);

	/* Every row covered: D changes nothing about whole-file retirement. The
	 * orphans quarantine the original bytes; no row is dropped first. */
	drop_rows(tdb, 3, 0);
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 3, true) == 0);
	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].retired == 2 && multi.sources[0].deleted == 0 && multi.backup == NULL);
	TALLOC_FREE(frame);
	CHECK(access(tdb, F_OK) == -1 && errno == ENOENT);
	CHECK(tc_source_stat_read(slot1, &after) == 0 && after.hash == before.hash && after.size == before.size);
	CHECK(access(slot2, F_OK) == -1 && errno == ENOENT);
	unlink(slot1);

	/* Rows go 1,000 per transaction. A commit that fails keeps the earlier
	 * chunks dropped and every row of its own. */
	drop_rows(tdb, 2500, DROP_ABSENT_DEV);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 2500, true) == 0);
	commit_error = true; commits_before_error = 1;
	CHECK(tc_multi_retire(&multi) == -1);
	commit_error = false; commits_before_error = -1;
	CHECK(multi.sources[0].deleted == TC_MULTI_DROP_CHUNK);
	for (k = 0, unverified = 0; k < multi.sources[0].scan.num_tdb_keys; k++)
		unverified += multi.sources[0].coverage[k] == 1;
	CHECK(unverified == 2500 - TC_MULTI_DROP_CHUNK);
	TALLOC_FREE(frame);
	CHECK(drop_present(tdb, DROP_DEV, 100, 2500) == 2500 - TC_MULTI_DROP_CHUNK);
	CHECK(drop_present(slot1, DROP_DEV, 100, 2500) == 2500);
	unlink(slot1);

	/* A copy that cannot be flushed drops nothing and leaves no copy that
	 * could pass for a quarantine. */
	drop_rows(tdb, 3, DROP_ABSENT_DEV);
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	frame = talloc_stackframe();
	CHECK(drop_request(&multi, frame, tdb, true, 3, true) == 0);
	fsync_error = EIO;
	CHECK(tc_multi_retire(&multi) == -1);
	fsync_error = 0;
	CHECK(multi.sources[0].deleted == 0 && multi.backup == NULL);
	TALLOC_FREE(frame);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));
	CHECK(access(slot1, F_OK) == -1 && errno == ENOENT);

	/* D belongs to a lone source's retire, before any K line, once. */
	frame = talloc_stackframe();
	{
		FILE *input;
		unsigned variant;

		multi_value(other, &(struct file_id){.devid = DROP_DEV, .inode = 1}, "com.apple.test", "o", 1);
		for (variant = 0; variant < 4; variant++) {
			char key_hex[33];
			struct stat st;

			input = tmpfile();
			CHECK(input != NULL);
			fprintf(input, "TCMIGRATE1\n");
			multi_source_line(input, 0, DROP_UUID, ".samba4/private/xattr.tdb", tdb);
			drop_key_hex(key_hex, DROP_DEV, 100);
			if (variant == 0) {
				/* Two sources: their order is their mtimes. */
				multi_source_line(input, 1, "22222222-2222-2222-2222-222222222222",
						  ".samba4/private/other.tdb", other);
				fprintf(input, "D\nE\n");
			} else if (variant == 1) {
				fprintf(input, "K 0 M %s\nD\nE\n", key_hex);
			} else if (variant == 2) {
				fprintf(input, "D\nD\nE\n");
			} else {
				/* A copy or cleanup walk never writes a source. */
				CHECK(stat(root, &st) == 0);
				fprintf(input, "D\nR 33333333-3333-3333-3333-333333333333 ");
				tc_hex_print(input, (const uint8_t *)root, strlen(root));
				fprintf(input, " %"PRIu64" %"PRIu64"\nE\n", (uint64_t)st.st_dev, (uint64_t)st.st_ino);
			}
			rewind(input);
			memset(&multi, 0, sizeof(multi));
			multi.ctx = frame;
			multi.retire = variant != 3;
			errno = 0;
			CHECK(tc_multi_read(&multi, input) == -1 && errno == EINVAL);
			fclose(input);
		}
		/* An S line after D would make the lone source one of two. */
		input = tmpfile();
		CHECK(input != NULL);
		fprintf(input, "TCMIGRATE1\n");
		multi_source_line(input, 0, DROP_UUID, ".samba4/private/xattr.tdb", tdb);
		fprintf(input, "D\n");
		multi_source_line(input, 1, "22222222-2222-2222-2222-222222222222",
				  ".samba4/private/other.tdb", other);
		fprintf(input, "E\n");
		rewind(input);
		memset(&multi, 0, sizeof(multi));
		multi.ctx = frame;
		multi.retire = true;
		errno = 0;
		CHECK(tc_multi_read(&multi, input) == -1 && errno == EINVAL);
		fclose(input);
	}
	TALLOC_FREE(frame);
	unlink(other);

	/* A power loss mid-commit leaves a recovery area that makes every
	 * read-only open fail. Inspect replays it before fingerprinting, and the
	 * interrupted drop is undone. */
	drop_rows(tdb, 3, DROP_ABSENT_DEV);
	{
		pid_t child = fork();
		CHECK(child != -1);
		if (child == 0) {
			struct tdb_context *raw = tdb_open(tdb, 0, TDB_DEFAULT, O_RDWR, 0);
			struct file_id id = {.devid = DROP_DEV, .inode = 100};
			uint8_t key[16];

			push_file_id_16(key, &id);
			if (raw == NULL || tdb_transaction_start(raw) != 0 ||
			    tdb_delete(raw, (TDB_DATA){.dptr = key, .dsize = sizeof(key)}) != 0 ||
			    tdb_transaction_prepare_commit(raw) != 0) {
				_exit(1);
			}
			_exit(0);
		}
		CHECK(child_exit_status(child) == 0);
	}
	frame = talloc_stackframe();
	CHECK(dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
				DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE) == NULL);
	TALLOC_FREE(frame);
	CHECK(read_stdout_capture(inspect_source, tdb, report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, "\"hash\":\"") != NULL);
	CHECK(drop_present(tdb, DROP_DEV, 100, 3) == 3);
	/* An intact database is never opened read-write. */
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	CHECK(read_stdout_capture(inspect_source, tdb, report_output, sizeof(report_output)) == 0);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));

	unlink(tdb);
	rmdir(private_dir);
	CHECK(rmdir(root) == 0);
}

/* On a device only, with TMPDIR on its HFS disk (the cross-exec runner sets
 * TMPDIR=/Volumes/dkN): the real kernel behaviour the migrator relies on for
 * 255-byte names and folder forks, then the migrator program's own walk over a
 * legacy database and ._ files, checked by reading the real attributes back.
 * Elsewhere it reports a skip and passes. */
/* Run the single-database program's copy and cleanup over root, as deploy
 * did before multi mode, and return cleanup's stats line in report_output. */
static void run_copy_and_cleanup(char **argv, const char *mode)
{
	argv[1] = discard_const_p(char, "copy");
	argv[3] = discard_const_p(char, mode);
	program_argv = argv;
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " errors=0\n") != NULL);
	argv[1] = discard_const_p(char, "cleanup");
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " errors=0\n") != NULL);
}

/* v3.1.1 telemetry: one file failed a deploy on every retry because its TDB
 * row held an all-zero FinderInfo. Apple's kernel drops that write (see the
 * syscall mock), so the verification read found nothing. In each legacy form
 * it is now no FinderInfo: nothing is written, a native value stays, and
 * cleanup retires the database. A value with any bit set still replaces the
 * native one. */
static void test_zero_finderinfo(void)
{
	char root[PATH_MAX] = "/tmp/tc-migrate-zero-finder.XXXXXX";
	char object[PATH_MAX], tdb_path[PATH_MAX];
	const uint8_t native[AFP_FinderSize] = {'M', '4', 'A', ' ', 'h', 'o', 'o', 'k'};
	const uint8_t acl[] = {1, 2, 3};
	uint8_t zero[AFP_FinderSize] = {0};
	uint8_t flagged[AFP_FinderSize] = {0};
	uint8_t afpinfo[AFP_INFO_SIZE + 1] = {0};
	uint8_t netatalk[82], flagged_netatalk[82];
	char *argv[] = {
		discard_const_p(char, "tc_xattr_hfs_migrate"), NULL, tdb_path, NULL, root, NULL,
	};
	const struct {
		const char *mode;
		const char *name;
		const uint8_t *value;
		size_t size;
	} forms[] = {
		{"netatalk", TC_NETATALK_META_XATTR, netatalk, sizeof(netatalk)},
		{"stream", TC_AFPINFO_XATTR, afpinfo, sizeof(afpinfo)},
		/* Neither decoder finds a value, so the raw Apple name is read. */
		{"netatalk", TC_FINDERINFO_XATTR, zero, sizeof(zero)},
	};
	struct test_xattr *stored;
	struct stat st;
	struct file_id id;
	size_t i;
	int with_native;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	CHECK(snprintf(object, sizeof(object), "%s/object", root) < (int)sizeof(object));
	CHECK(snprintf(tdb_path, sizeof(tdb_path), "%s/xattr.tdb", root) < (int)sizeof(tdb_path));
	make_appledouble(netatalk, sizeof(netatalk), AFP_FinderSize, NULL, 0);
	PUSH_BE_U32(afpinfo, 0, AFP_Signature);
	PUSH_BE_U32(afpinfo, 4, AFP_Version);

	for (i = 0; i < ARRAY_SIZE(forms); i++) {
		for (with_native = 0; with_native < 2; with_native++) {
			write_file(object, "m4a", 3);
			CHECK(stat(object, &st) == 0);
			id = tc_file_id(&st);
			multi_value(tdb_path, &id, forms[i].name, forms[i].value, forms[i].size);
			multi_value(tdb_path, &id, "security.NTACL", acl, sizeof(acl));
			reset_xattrs();
			if (with_native) {
				int fd = open(object, O_RDONLY);

				CHECK(fd != -1);
				CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR,
							   native, sizeof(native), 0) == 0);
				close(fd);
			}
			run_copy_and_cleanup(argv, forms[i].mode);
			/* The row's other value moved and the database was retired. */
			CHECK(strstr(report_output, " finderinfo_written=0 ") != NULL);
			CHECK(strstr(report_output, " tdb_deleted=1 ") != NULL);
			CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
			stored = find_xattr("security.NTACL");
			CHECK(stored != NULL && stored->size == sizeof(acl) &&
			      memcmp(stored->value, acl, sizeof(acl)) == 0);
			stored = find_xattr(TC_FINDERINFO_XATTR);
			if (with_native) {
				CHECK(stored != NULL && stored->size == sizeof(native) &&
				      memcmp(stored->value, native, sizeof(native)) == 0);
			} else {
				CHECK(stored == NULL);
			}
			unlink(object);
		}
	}

	/* Only exactly zero is absent: one bit in the extended half still makes
	 * the legacy value replace the native one. */
	flagged[AFP_FinderSize - 1] = 0x01;
	make_appledouble(flagged_netatalk, sizeof(flagged_netatalk), AFP_FinderSize, NULL, 0);
	memcpy(flagged_netatalk + TC_AD_HEADER_SIZE + 2 * TC_AD_ENTRY_SIZE, flagged, sizeof(flagged));
	write_file(object, "m4a", 3);
	CHECK(stat(object, &st) == 0);
	id = tc_file_id(&st);
	multi_value(tdb_path, &id, TC_NETATALK_META_XATTR, flagged_netatalk, sizeof(flagged_netatalk));
	reset_xattrs();
	{
		int fd = open(object, O_RDONLY);

		CHECK(fd != -1);
		CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR, native, sizeof(native), 0) == 0);
		close(fd);
	}
	run_copy_and_cleanup(argv, "netatalk");
	CHECK(access(tdb_path, F_OK) == -1 && errno == ENOENT);
	stored = find_xattr(TC_FINDERINFO_XATTR);
	CHECK(stored != NULL && stored->size == sizeof(flagged) &&
	      memcmp(stored->value, flagged, sizeof(flagged)) == 0);

	unlink(object);
	CHECK(rmdir(root) == 0);
}

static void test_hfs(void)
{
#if defined(__NetBSD__)
	TALLOC_CTX *frame = talloc_stackframe();
	const char *tmpdir = getenv("TMPDIR");
	char root[PATH_MAX], tdb[PATH_MAX], quarantine[PATH_MAX], path[PATH_MAX];
	char plain[PATH_MAX], plain_sidecar[PATH_MAX], bundle[PATH_MAX];
	char bundle_sidecar[PATH_MAX], folder[PATH_MAX], name[256];
	char zero_none[PATH_MAX], zero_keep[PATH_MAX];
	char *argv[] = {"migrate", "copy", tdb, "stream", root, NULL};
	uint8_t finder[AFP_FinderSize] = {'T', 'E', 'X', 'T', 't', 't', 'x', 't'};
	const uint8_t zero_finder[AFP_FinderSize] = {0};
	uint8_t zero_meta[82];
	uint8_t fork_data[64], old_fork[10], value[82 + sizeof(fork_data)], got[128];
	struct statvfs sv;
	struct file_id id;
	struct stat st;
	int fd;

	if (tmpdir == NULL || statvfs(tmpdir, &sv) != 0 || strcmp(sv.f_fstypename, "hfs") != 0) {
		printf("hfs: skipped, TMPDIR is not on an HFS volume\n");
		TALLOC_FREE(frame);
		return;
	}
	CHECK(snprintf(root, sizeof(root), "%s/tc-migrate-hfs.XXXXXX", tmpdir) < (int)sizeof(root));
	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	real_hfs = true;
	snprintf(tdb, sizeof(tdb), "%s/xattr.tdb", root);
	snprintf(quarantine, sizeof(quarantine), "%s.orphaned.1", tdb);
	snprintf(plain, sizeof(plain), "%s/plain", root);
	snprintf(plain_sidecar, sizeof(plain_sidecar), "%s/._plain", root);
	snprintf(bundle, sizeof(bundle), "%s/pass.txt.rtfd", root);
	snprintf(bundle_sidecar, sizeof(bundle_sidecar), "%s/._pass.txt.rtfd", root);
	snprintf(folder, sizeof(folder), "%s/Old.rtfd", root);
	memset(fork_data, 0xa5, sizeof(fork_data));
	memset(old_fork, 0x5a, sizeof(old_fork));

	/* A file with FinderInfo and a fork in its ._ file becomes native. */
	write_file(plain, "plain", 5);
	make_appledouble(value, sizeof(value), AFP_FinderSize, fork_data, sizeof(fork_data));
	memcpy(value + TC_AD_HEADER_SIZE + 2 * TC_AD_ENTRY_SIZE, finder, sizeof(finder));
	write_file(plain_sidecar, value, sizeof(value));
	/* A folder bundle whose ._ file holds a fork (v3.1.1 telemetry). */
	CHECK(mkdir(bundle, 0755) == 0);
	make_appledouble(value, sizeof(value), AFP_FinderSize, fork_data, sizeof(fork_data));
	write_file(bundle_sidecar, value, sizeof(value));
	/* A folder whose fork and one plain value are in the Samba database. */
	CHECK(mkdir(folder, 0755) == 0 && stat(folder, &st) == 0);
	id = tc_file_id(&st);
	multi_value(tdb, &id, TC_RESOURCEFORK_XATTR, old_fork, sizeof(old_fork));
	multi_value(tdb, &id, "com.apple.test", "abc", 3);
	/* A 255-byte name, which HFS allows; its "._" name is 257 bytes. */
	memset(name, 'a', 255);
	name[255] = '\0';
	snprintf(path, sizeof(path), "%s/%s", root, name);
	write_file(path, "long", 4);
	/* Two rows whose netatalk FinderInfo is all zero (v3.1.1 telemetry):
	 * one file has no native FinderInfo, the other has its own. */
	make_appledouble(zero_meta, sizeof(zero_meta), AFP_FinderSize, NULL, 0);
	snprintf(zero_none, sizeof(zero_none), "%s/none.m4a", root);
	write_file(zero_none, "m4a", 3);
	CHECK(stat(zero_none, &st) == 0);
	id = tc_file_id(&st);
	multi_value(tdb, &id, TC_NETATALK_META_XATTR, zero_meta, sizeof(zero_meta));
	multi_value(tdb, &id, "com.apple.test", "abc", 3);
	snprintf(zero_keep, sizeof(zero_keep), "%s/keep.m4a", root);
	write_file(zero_keep, "m4a", 3);
	CHECK(stat(zero_keep, &st) == 0);
	id = tc_file_id(&st);
	multi_value(tdb, &id, TC_NETATALK_META_XATTR, zero_meta, sizeof(zero_meta));
	fd = open(zero_keep, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR, finder, sizeof(finder), 0) == 0);
	close(fd);

	/* The kernel behaviour the migrator's rules stand on. */
	snprintf(path, sizeof(path), "%s/._%s", root, name);
	CHECK(open(path, O_RDONLY | O_NOFOLLOW) == -1 && errno == ENAMETOOLONG);
	snprintf(path, sizeof(path), "%s/..namedfork/rsrc", folder);
	CHECK(open(path, O_RDWR | O_CREAT, 0600) == -1 && errno == ENOENT);
	fd = open(folder, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fsetxattr(fd, TC_RESOURCEFORK_XATTR, "x", 1, 0) == -1 && errno == EPERM);
	close(fd);
	/* Writing an all-zero FinderInfo succeeds and leaves none. */
	fd = open(zero_none, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR, finder, sizeof(finder), 0) == 0);
	CHECK(tc_airport_fsetxattr(fd, TC_FINDERINFO_XATTR, zero_finder, sizeof(zero_finder), 0) == 0);
	CHECK(tc_airport_fgetxattr(fd, TC_FINDERINFO_XATTR, got, sizeof(got)) == -1 && errno == ENOATTR);
	close(fd);

	/* The migrator program over the whole tree, as deploy runs it. */
	program_argv = argv;
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " folder_forks=2 ") != NULL && strstr(report_output, " errors=0\n") != NULL);
	argv[1] = "cleanup";
	CHECK(read_stdout_capture(run_program_main, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, " folder_forks=2 ") != NULL && strstr(report_output, " errors=0\n") != NULL);
	CHECK(strstr(report_output, " sidecars_deleted=1 ") != NULL && strstr(report_output, " sidecars_kept=1 ") != NULL);
	CHECK(strstr(report_output, " tdb_quarantined=1 ") != NULL);

	/* The file's metadata is native and its ._ file is gone. */
	fd = open(plain, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fgetxattr(fd, TC_FINDERINFO_XATTR, got, sizeof(got)) == AFP_FinderSize);
	CHECK(memcmp(got, finder, sizeof(finder)) == 0);
	close(fd);
	snprintf(path, sizeof(path), "%s/..namedfork/rsrc", plain);
	fd = open(path, O_RDONLY);
	CHECK(fd >= 0 && read(fd, got, sizeof(got)) == (ssize_t)sizeof(fork_data));
	CHECK(memcmp(got, fork_data, sizeof(fork_data)) == 0);
	close(fd);
	CHECK(access(plain_sidecar, F_OK) == -1 && errno == ENOENT);
	/* An all-zero FinderInfo row wrote none; its other value moved, and the
	 * file with its own FinderInfo kept it. */
	fd = open(zero_none, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fgetxattr(fd, TC_FINDERINFO_XATTR, got, sizeof(got)) == -1 && errno == ENOATTR);
	CHECK(tc_airport_fgetxattr(fd, "com.apple.test", got, sizeof(got)) == 3 && memcmp(got, "abc", 3) == 0);
	close(fd);
	fd = open(zero_keep, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fgetxattr(fd, TC_FINDERINFO_XATTR, got, sizeof(got)) == AFP_FinderSize);
	CHECK(memcmp(got, finder, sizeof(finder)) == 0);
	close(fd);
	/* Folder forks stay in legacy storage; the folder's other value moved. */
	CHECK(stat(bundle_sidecar, &st) == 0 && st.st_size == (off_t)sizeof(value));
	fd = open(folder, O_RDONLY);
	CHECK(fd >= 0);
	CHECK(tc_airport_fgetxattr(fd, "com.apple.test", got, sizeof(got)) == 3 && memcmp(got, "abc", 3) == 0);
	close(fd);
	CHECK(access(tdb, F_OK) == -1 && access(quarantine, F_OK) == 0);

	real_hfs = false;
	unlink(quarantine);
	unlink(plain);
	unlink(zero_none);
	unlink(zero_keep);
	unlink(bundle_sidecar);
	rmdir(bundle);
	rmdir(folder);
	snprintf(path, sizeof(path), "%s/%s", root, name);
	unlink(path);
	CHECK(rmdir(root) == 0);
	TALLOC_FREE(frame);
#else
	printf("hfs: skipped, needs an Apple AirPort NetBSD kernel\n");
#endif
}

/* Apple's shortened listing of a long name fills 255 bytes. */
static char shortened_name[256];

/* "/Volumes/dk2/" and a name of length bytes ending in tail. */
static const char *named_path(char *out, size_t size, size_t length, const char *tail)
{
	size_t prefix = strlen("/Volumes/dk2/"), pad = length - strlen(tail);

	CHECK(prefix + length < size && strlen(tail) <= length);
	memcpy(out, "/Volumes/dk2/", prefix);
	memset(out + prefix, 'S', pad);
	memcpy(out + prefix + pad, tail, strlen(tail) + 1);
	return out;
}

/* Files the walk cannot use are left alone instead of failing the volume. */
static void skips_tree(const char *root, char paths[][512], size_t count)
{
	const char *const names[] = {
		"object", "lost", "long", shortened_name, "hidden", "hidden/inner",
		"bad", "._bad", "odd", "._odd", "link", "._link", "eio", "._eio", "._gone",
	};
	size_t i;

	CHECK(count == ARRAY_SIZE(names));
	for (i = 0; i < count; i++) {
		CHECK((size_t)snprintf(paths[i], 512, "%s/%s", root, names[i]) < 512);
	}
}

/* Each reason keeps its own examples, so one that floods the walk cannot
 * crowd out another; unreachable ._ names are only logged. */
static void test_skip_examples(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct tc_skip_report report = {.ctx = frame};
	struct tc_migration migration = {.mem_ctx = frame, .skipped = &report};
	char path[64];
	size_t i, vanished = 0;

	for (i = 0; i < TC_SKIP_EXAMPLES + 2; i++) {
		snprintf(path, sizeof(path), "/Volumes/dk2/gone%zu", i);
		tc_skip_entry(&migration, TC_SKIP_NOT_FOUND, path);
	}
	tc_skip_entry(&migration, TC_SKIP_NAME_TOO_LONG, "/Volumes/dk2/Song#7A45B.tmp");
	tc_skip_entry(&migration, TC_SKIP_NAME_TOO_LONG, "/Volumes/dk2/._Song#7A45C.tmp");
	tc_skip_entry(&migration, TC_SKIP_NOT_FOUND, "/Volumes/dk2/._gone");
	tc_skip_entry(&migration, TC_SKIP_MALFORMED, "/Volumes/dk2/._bad");
	CHECK(report.by_reason[TC_SKIP_NOT_FOUND] == TC_SKIP_EXAMPLES + 2);
	CHECK(report.by_reason[TC_SKIP_NAME_TOO_LONG] == 1 && report.by_reason[TC_SKIP_MALFORMED] == 1);
	CHECK(tc_skipped(&report, true) == TC_SKIP_EXAMPLES + 3 && tc_skipped(&report, false) == 1);
	CHECK(report.sidecars_unreachable == 2);
	CHECK(report.count == TC_SKIP_EXAMPLES + 2);
	for (i = 0; i < report.count; i++) {
		vanished += report.items[i].reason == TC_SKIP_NOT_FOUND;
		CHECK(strstr(report.items[i].path, "/._") == NULL || report.items[i].reason == TC_SKIP_MALFORMED);
	}
	CHECK(vanished == TC_SKIP_EXAMPLES);
	CHECK(!strcmp(report.items[TC_SKIP_EXAMPLES].path, "/Volumes/dk2/Song#7A45B.tmp"));
	TALLOC_FREE(frame);
}

/* A name lstat found but open cannot (renamed in between) is skipped too, and
 * a folder skipped that way is not walked; any other open error still fails. */
static void test_skip_on_open(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct tc_skip_report report = {.ctx = frame};
	struct tc_migration m = {.mem_ctx = frame, .phase = TC_PHASE_COPY, .skipped = &report};
	char root[PATH_MAX] = "/tmp/tc-skip-open.XXXXXX", moved[PATH_MAX], inner[PATH_MAX], kept[PATH_MAX];
	struct stat st;

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	CHECK((size_t)snprintf(moved, sizeof(moved), "%s/moved", root) < sizeof(moved));
	CHECK((size_t)snprintf(inner, sizeof(inner), "%s/inner", moved) < sizeof(inner));
	CHECK((size_t)snprintf(kept, sizeof(kept), "%s/kept", root) < sizeof(kept));
	CHECK(mkdir(moved, 0700) == 0);
	write_file(inner, "x", 1);
	write_file(kept, "x", 1);
	CHECK(stat(root, &st) == 0);
	m.root_dev = st.st_dev;
	failed_open = "moved";
	failed_open_error = ENOENT;
	CHECK(tc_scan_path(&m, root, false, false) == 0);
	/* The root, moved and kept were counted; inner was never reached. */
	CHECK(m.counts.entries == 3);
	CHECK(report.by_reason[TC_SKIP_NOT_FOUND] == 1 && report.count == 1);
	CHECK(strcmp(report.items[0].path, moved) == 0);

	failed_open_error = EACCES;
	ZERO_STRUCT(m.counts);
	CHECK(tc_scan_path(&m, root, false, false) == -1);
	CHECK(m.first_error == EACCES && strcmp(m.first_error_path, moved) == 0);
	CHECK(report.by_reason[TC_SKIP_NOT_FOUND] == 1);
	failed_open = NULL;
	CHECK(unlink(inner) == 0 && rmdir(moved) == 0 && unlink(kept) == 0 && rmdir(root) == 0);
	TALLOC_FREE(frame);
}

static void test_skips(void)
{
	enum { OBJECT, LOST, LONG, SHORTENED, HIDDEN, INNER, BAD, BAD_AD, ODD, ODD_AD, LINK, LINK_AD, EIO_FILE, EIO_AD,
	       GONE_AD, COUNT };
	TALLOC_CTX *frame = talloc_stackframe();
	char root[PATH_MAX] = "/tmp/tc-skips.XXXXXX", private_dir[128], old[160], newer[160];
	char paths[COUNT][512], expected[2 * 512 + 64], path_hex[2 * 512], quarantine[192], named[512];
	struct timeval dates[2] = {{.tv_sec = 1234567890}, {.tv_sec = 1234567890}};
	struct tc_multi multi;
	struct tc_counts counts;
	struct file_id object_id, lost_id, inner_id;
	struct stat st;
	uint8_t malformed[82], unsupported[82], plain[82];
	size_t i;

	/* Only Apple's shortened form counts as a long name: a name that fills
	 * the 255 bytes, short of one multibyte character, and ends in its
	 * catalog id. Any other name lstat cannot find vanished. */
	CHECK(tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#7A45B.tmp")));
	CHECK(tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#7A45B")));
	CHECK(tc_shortened_hfs_name(named_path(named, sizeof(named), 250, "#7A45B.tmp")));
	CHECK(!tc_shortened_hfs_name(named_path(named, sizeof(named), 249, "#7A45B.tmp")));
	CHECK(!tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#7a45b.tmp")));
	CHECK(!tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#.tmp")));
	CHECK(!tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#123456789.tmp")));
	CHECK(!tc_shortened_hfs_name(named_path(named, sizeof(named), 255, "#7A45B-2.tmp")));
	CHECK(!tc_shortened_hfs_name("/Volumes/dk2/Invoice #2024.pdf"));
	snprintf(named, sizeof(named), "/Volumes/dk2/A#1/%0255d", 0);
	CHECK(!tc_shortened_hfs_name(named));
	memset(shortened_name, 'S', 255 - strlen("#7A45B.tmp"));
	memcpy(shortened_name + 255 - strlen("#7A45B.tmp"), "#7A45B.tmp", sizeof("#7A45B.tmp"));

	CHECK(mkdtemp(scratch_path(root, sizeof(root))) != NULL);
	snprintf(private_dir, sizeof(private_dir), "%s/.samba4", root);
	CHECK(mkdir(private_dir, 0700) == 0);
	snprintf(old, sizeof(old), "%s/old.tdb", private_dir);
	snprintf(newer, sizeof(newer), "%s/new.tdb", private_dir);
	skips_tree(root, paths, COUNT);
	CHECK(mkdir(paths[HIDDEN], 0700) == 0);
	for (i = 0; i < COUNT; i++) {
		if (i != HIDDEN && i != LINK_AD && (strstr(paths[i], "/._") == NULL || i == GONE_AD)) {
			write_file(paths[i], "x", 1);
		}
	}
	CHECK(stat(paths[OBJECT], &st) == 0); object_id = tc_file_id(&st);
	CHECK(stat(paths[LOST], &st) == 0); lost_id = tc_file_id(&st);
	CHECK(stat(paths[INNER], &st) == 0); inner_id = tc_file_id(&st);
	multi_value(old, &object_id, "com.apple.test", "v", 1);
	multi_value(newer, &object_id, "com.apple.test", "v", 1);
	multi_value(old, &lost_id, "com.apple.lost", "l", 1);
	multi_value(old, &inner_id, "com.apple.inner", "i", 1);
	/* No entries at all: a container nothing in can be trusted. */
	make_appledouble(malformed, sizeof(malformed), AFP_FinderSize, NULL, 0);
	PUSH_BE_U16(malformed, 24, 0);
	write_file(paths[BAD_AD], malformed, sizeof(malformed));
	/* A FinderInfo worth migrating beside an entry this tool does not convert. */
	make_appledouble(unsupported, sizeof(unsupported), AFP_FinderSize, NULL, 0);
	unsupported[50] = 0x41;
	PUSH_BE_U32(unsupported, 38, 3);
	write_file(paths[ODD_AD], unsupported, sizeof(unsupported));
	CHECK(symlink("object", paths[LINK_AD]) == 0);
	make_appledouble(plain, sizeof(plain), AFP_FinderSize, NULL, 0);
	write_file(paths[EIO_AD], plain, sizeof(plain));
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	failed_lstats[0].name = "lost"; failed_lstats[0].error = ENOENT;
	failed_lstats[1].name = "long"; failed_lstats[1].error = ENAMETOOLONG;
	failed_lstats[2].name = "hidden"; failed_lstats[2].error = ENOENT;
	failed_lstats[3].name = "eio"; failed_lstats[3].error = ENOENT;
	/* Apple's listing of a name over 255 bytes: lstat cannot find it. */
	failed_lstats[4].name = shortened_name; failed_lstats[4].error = ENOENT;
	/* A sidecar that vanished is logged, never reported. */
	failed_lstats[5].name = "._gone"; failed_lstats[5].error = ENOENT;

	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(tc_skipped(&multi.skipped, true) == 5 && tc_skipped(&multi.skipped, false) == 3);
	CHECK(multi.skipped.count == 8);
	/* The vanished ._gone is counted apart, for the log only. */
	CHECK(multi.skipped.sidecars_unreachable == 1);
	CHECK(find_xattr("com.apple.test") != NULL);
	CHECK(find_xattr(TC_FINDERINFO_XATTR) != NULL && find_xattr(TC_FINDERINFO_XATTR)->value[0] == 0x41);
	CHECK(find_xattr("com.apple.lost") == NULL && find_xattr("com.apple.inner") == NULL);

	/* Cleanup keeps every ._ file it could not use, and the rows of files it
	 * never reached are orphans: retirement quarantines their database. */
	multi.phase = TC_PHASE_CLEANUP;
	CHECK(tc_multi_scan(&multi, &counts) == 0);
	CHECK(access(paths[BAD_AD], F_OK) == 0 && access(paths[ODD_AD], F_OK) == 0);
	CHECK(lstat(paths[LINK_AD], &st) == 0 && S_ISLNK(st.st_mode));
	CHECK(counts.sidecars_kept == 2);
	CHECK(coverage_of(&multi.sources[0], &object_id) == 1);
	CHECK(coverage_of(&multi.sources[0], &lost_id) == 2);
	CHECK(coverage_of(&multi.sources[0], &inner_id) == 2);

	report_multi = &multi; report_counts = &counts;
	CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
	CHECK(strstr(report_output, "\"skipped\":{\"not_found\":3,\"name_too_long\":2,\"malformed\":1,"
			  "\"unsupported\":1,\"not_a_file\":1,\"items\":[") != NULL);
	hex_string(path_hex, paths[LONG], strlen(paths[LONG]));
	snprintf(expected, sizeof(expected),
		 "{\"reason\":\"name_too_long\",\"path_hex\":\"%s\"}", path_hex);
	CHECK(strstr(report_output, expected) != NULL);
	hex_string(path_hex, paths[SHORTENED], strlen(paths[SHORTENED]));
	snprintf(expected, sizeof(expected),
		 "{\"reason\":\"name_too_long\",\"path_hex\":\"%s\"}", path_hex);
	CHECK(strstr(report_output, expected) != NULL);
	hex_string(path_hex, paths[ODD_AD], strlen(paths[ODD_AD]));
	snprintf(expected, sizeof(expected),
		 "{\"reason\":\"unsupported\",\"path_hex\":\"%s\"}", path_hex);
	CHECK(strstr(report_output, expected) != NULL);
	CHECK(strstr(report_output, "\"reason\":\"malformed\"") != NULL);
	CHECK(strstr(report_output, "\"reason\":\"not_a_file\"") != NULL);
	CHECK(strstr(report_output, "\"reason\":\"not_found\"") != NULL);
	hex_string(path_hex, paths[GONE_AD], strlen(paths[GONE_AD]));
	CHECK(strstr(report_output, path_hex) == NULL);

	CHECK(tc_multi_retire(&multi) == 0);
	CHECK(multi.sources[0].retired == 2 && multi.sources[1].retired == 1);
	snprintf(quarantine, sizeof(quarantine), "%s.orphaned.1", old);
	CHECK(access(old, F_OK) != 0 && access(newer, F_OK) != 0 && access(quarantine, F_OK) == 0);
	CHECK(unlink(quarantine) == 0);

	/* A read that fails on a ._ file is still an error, and the failure names
	 * the first error and where it happened. */
	failed_lstats[3].name = NULL;
	CHECK(stat(paths[EIO_AD], &st) == 0);
	injected_read_inode = st.st_ino;
	injected_read_offset = 0;
	multi_value(old, &object_id, "com.apple.test", "v", 1);
	multi_value(newer, &object_id, "com.apple.test", "v", 1);
	CHECK(utimes(old, dates) == 0 && utimes(newer, dates) == 0);
	TALLOC_FREE(frame);
	frame = talloc_stackframe();
	multi_prepare(&multi, frame, root, old, newer);
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == -1);
	CHECK(errno == EIO && multi.error_path != NULL && strcmp(multi.error_path, paths[EIO_FILE]) == 0);
	injected_read_inode = 0;

	/* Any other lstat error on a listed name still fails the walk. */
	failed_lstats[3].name = "eio"; failed_lstats[3].error = EACCES;
	reset_xattrs();
	CHECK(tc_multi_scan(&multi, &counts) == -1);
	CHECK(errno == EACCES && strcmp(multi.error_path, paths[EIO_FILE]) == 0);
	failed_lstats[3].name = "eio"; failed_lstats[3].error = ENOENT;

	/* A volume unmounted mid-walk fails the walk instead of passing as a
	 * flood of skipped names, and cleanup removes nothing from it. */
	multi.phase = TC_PHASE_CLEANUP;
	reset_xattrs();
	vanishing_root = root;
	vanished_to[0] = '\0';
	CHECK(tc_multi_scan(&multi, &counts) == -1);
	CHECK(errno == ESTALE);
	CHECK(coverage_of(&multi.sources[0], &object_id) == 0);
	vanishing_root = NULL;
	CHECK(rmdir(root) == 0 && rename(vanished_to, root) == 0);
	CHECK(access(paths[BAD_AD], F_OK) == 0 && access(paths[OBJECT], F_OK) == 0);

	ZERO_ARRAY(failed_lstats);
	for (i = COUNT; i > 0; i--) {
		if (i - 1 == HIDDEN) {
			CHECK(rmdir(paths[HIDDEN]) == 0);
		} else {
			CHECK(unlink(paths[i - 1]) == 0);
		}
	}
	unlink(old); unlink(newer); rmdir(private_dir); CHECK(rmdir(root) == 0);
	TALLOC_FREE(frame);
}

/* Break every record of a TDB: their magic, in this machine's byte order. */
static void damage_records(const char *path)
{
	static const uint32_t record_magic = 0x26011999U;
	uint8_t *data;
	struct stat st;
	off_t offset;
	unsigned damaged = 0;
	int fd = open(path, O_RDWR);

	CHECK(fd != -1 && fstat(fd, &st) == 0);
	data = talloc_array(NULL, uint8_t, st.st_size);
	CHECK(data != NULL && pread(fd, data, st.st_size, 0) == st.st_size);
	for (offset = 0; offset + (off_t)sizeof(record_magic) <= st.st_size; offset += sizeof(record_magic)) {
		if (memcmp(data + offset, &record_magic, sizeof(record_magic)) == 0) {
			const uint8_t zero[sizeof(record_magic)] = {0};
			CHECK(pwrite(fd, zero, sizeof(zero), offset) == (ssize_t)sizeof(zero));
			damaged++;
		}
	}
	CHECK(damaged > 0);
	TALLOC_FREE(data);
	close(fd);
}

/* Deploy keeps the databases newer than the one a copy failed on, and learns
 * which that was from two lines: each source's before its records are read,
 * and another once they all are (source_being_read in deploy/migration.py). */
static void test_multi_names_the_source_it_was_reading(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	char dir[PATH_MAX] = "/tmp/tc-source.XXXXXX", paths[2][PATH_MAX + 16], opened[2][PATH_MAX + 128];
	char *log = talloc_array(frame, char, 65536);
	struct file_id id = {.devid = 1, .inode = 2};
	struct tc_multi multi;
	struct stat st;
	size_t bad, i;

	CHECK(log != NULL && mkdtemp(scratch_path(dir, sizeof(dir))) != NULL && stat(dir, &st) == 0);
	for (bad = 0; bad < 2; bad++) {
		FILE *input = tmpfile();
		int saved, capture;

		CHECK(input != NULL);
		fprintf(input, "TCMIGRATE1\n");
		for (i = 0; i < 2; i++) {
			char relative[32];
			snprintf(paths[i], sizeof(paths[i]), "%s/%zu.tdb", dir, i);
			snprintf(relative, sizeof(relative), ".samba4/private/%zu.tdb", i);
			multi_value(paths[i], &id, "user.DOSATTRIB", "x", 1);
			if (i == bad) damage_records(paths[i]);
			multi_source_line(input, i, "11111111-1111-1111-1111-111111111111", relative, paths[i]);
			snprintf(opened[i], sizeof(opened[i]),
				 "source db=%zu/2 uuid=11111111-1111-1111-1111-111111111111 path=%s ", i + 1, paths[i]);
		}
		fprintf(input, "R 33333333-3333-3333-3333-333333333333 ");
		tc_hex_print(input, (const uint8_t *)dir, strlen(dir));
		fprintf(input, " %"PRIu64" %"PRIu64"\nE\n", (uint64_t)st.st_dev, (uint64_t)st.st_ino);
		rewind(input);
		memset(&multi, 0, sizeof(multi)); multi.ctx = frame;
		capture = stderr_capture_begin(&saved);
		CHECK(tc_multi_read(&multi, input) == -1);
		stderr_capture_end(capture, saved, log, 65536);
		fclose(input);
		CHECK(strstr(log, opened[0]) != NULL && (strstr(log, "source db=1 keys=1 ") != NULL) == (bad == 1));
		CHECK((strstr(log, opened[1]) != NULL) == (bad == 1) && strstr(log, "source db=2 keys=") == NULL);
		CHECK(strstr(log, "\nunable to enumerate TDB records: NT_STATUS_INTERNAL_DB_CORRUPTION\n") != NULL);
		for (i = 0; i < 2; i++) {
			TALLOC_FREE(multi.sources[i].scan.db);
			CHECK(unlink(paths[i]) == 0);
		}
	}
	CHECK(rmdir(dir) == 0);
	TALLOC_FREE(frame);
}

/* Deploy counts a source's records, then holds their keys in one allocation of
 * exactly that size when the device can spare it, with no fixed count of
 * records (issue 454). Every source is read before anything is written, so a
 * run that finds too little memory leaves the database as it was and exits
 * TC_MEMORY_EXIT, which deploy takes as "install without migrating". More
 * than 2^18 records, so a fixed limit of that size fails here. */
#define MEMORY_TEST_KEYS (262144 + 1000)
static void memory_key(uint8_t key[16], uint64_t devid, size_t index)
{
	struct file_id id = {.devid = devid, .inode = index + 1};
	push_file_id_16(key, &id);
}
/* One source; a copy request walks root, a retire request names every key
 * as a proven orphan. */
static void memory_request(const char *request, const char *root, const char *tdb, bool retire)
{
	FILE *input = fopen(request, "w");
	struct stat st;
	size_t i;
	CHECK(input != NULL && stat(root, &st) == 0);
	fprintf(input, "TCMIGRATE1\n");
	multi_source_line(input, 0, "11111111-1111-1111-1111-111111111111", ".samba4/private/keys.tdb", tdb);
	if (retire) {
		for (i = 0; i < MEMORY_TEST_KEYS; i++) {
			uint8_t key[16];
			memory_key(key, st.st_dev, i);
			fprintf(input, "K 0 O ");
			tc_hex_print(input, key, sizeof(key));
			fprintf(input, "\n");
		}
	} else {
		fprintf(input, "R 33333333-3333-3333-3333-333333333333 ");
		tc_hex_print(input, (const uint8_t *)root, strlen(root));
		fprintf(input, " %"PRIu64" %"PRIu64"\n", (uint64_t)st.st_dev, (uint64_t)st.st_ino);
	}
	fprintf(input, "E\n");
	CHECK(fclose(input) == 0);
}
static int memory_read(TALLOC_CTX *ctx, struct tc_multi *multi, const char *request, bool retire)
{
	FILE *input = fopen(request, "r");
	int result, error;
	CHECK(input != NULL);
	memset(multi, 0, sizeof(*multi));
	multi->ctx = ctx;
	multi->phase = retire ? TC_PHASE_CLEANUP : TC_PHASE_COPY;
	multi->retire = retire;
	result = tc_multi_read(multi, input);
	error = errno;
	fclose(input);
	errno = error;
	return result;
}
/* The program's status for a request on its stdin, as deploy runs it. */
static int memory_main(const char *request, const char *phase)
{
	int result;
	CHECK(freopen(request, "r", stdin) != NULL);
	result = tc_multi_main(phase);
	CHECK(freopen("/dev/null", "r", stdin) != NULL);
	return result;
}
#if defined(__NetBSD__) && __NetBSD_Version__ < 500000000
/* NetBSD 4's phkmalloc stops at the data limit (RLIMIT_DATA), which the
 * kernel's free memory does not show. A process of its own, run by
 * test_memory: a fresh heap holds no block an earlier case freed, which could
 * take the keys without growing. */
#define MEMORY_DATA_LIMIT_CASE "memory_data_limit"
/* This program, for execvp: its absolute path when started by one (a case may
 * change directory first), otherwise the name PATH found it by. */
static char memory_program[PATH_MAX];
extern char etext;
static int memory_data_limit(const char *request)
{
	struct rlimit limit;
	CHECK(getrlimit(RLIMIT_DATA, &limit) == 0);
	/* 2 MiB past the data the process holds, counted from the end of its
	 * text, which comes no later than the start of its data: room for all
	 * but the keys' 5.3 MB. */
	limit.rlim_cur = (rlim_t)((char *)sbrk(0) - &etext) + 2 * 1024 * 1024;
	CHECK(setrlimit(RLIMIT_DATA, &limit) == 0);
	return memory_main(request, "copy") == TC_MEMORY_EXIT ? 0 : 1;
}
#endif
static void test_memory(void)
{
	TALLOC_CTX *frame = talloc_stackframe();
	const char *tmpdir = getenv("TMPDIR");
	char dir[PATH_MAX], tdb[PATH_MAX + 16], malformed[PATH_MAX + 32], request[PATH_MAX + 16],
		quarantine[PATH_MAX + 32];
	const uint8_t value[] = {'v', 'a', 'l', 'u', 'e'};
	uint8_t key[16], wide_key[17] = {0};
	struct db_context *db;
	struct tc_source_stat before, after;
	struct tc_multi multi;
	struct stat st;
	size_t i;
	uint64_t need;

	/* The TDB holds about 24 MB, more than NetBSD 4's drivers' RAM disk:
	 * it goes on TMPDIR, the data disk on a device. */
	CHECK((size_t)snprintf(dir, sizeof(dir), "%s/tc-memory.XXXXXX",
			       tmpdir != NULL && *tmpdir != '\0' ? tmpdir : "/tmp") < sizeof(dir));
	CHECK(mkdtemp(dir) != NULL && stat(dir, &st) == 0);
	snprintf(tdb, sizeof(tdb), "%s/keys.tdb", dir);
	snprintf(malformed, sizeof(malformed), "%s/malformed.tdb", dir);
	snprintf(request, sizeof(request), "%s/request", dir);
	snprintf(quarantine, sizeof(quarantine), "%s/keys.tdb.orphaned.1", dir);
	/* A wide hash table keeps building 263,144 records quick. */
	db = dbwrap_local_open(frame, tdb, 131071, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL && dbwrap_transaction_start(db) == 0);
	for (i = 0; i < MEMORY_TEST_KEYS; i++) {
		memory_key(key, st.st_dev, i);
		CHECK(NT_STATUS_IS_OK(dbwrap_store(db, (TDB_DATA){.dptr = key, .dsize = sizeof(key)},
			(TDB_DATA){.dptr = (uint8_t *)value, .dsize = sizeof(value)}, DBWRAP_INSERT)));
	}
	CHECK(dbwrap_transaction_commit(db) == 0);
	TALLOC_FREE(db);
	CHECK(tc_source_stat_read(tdb, &before) == 0);
	/* Each key and its coverage byte, nothing rounded up. */
	need = (uint64_t)MEMORY_TEST_KEYS * (sizeof(struct tc_tdb_key) + 1);

	/* A byte short: refused after counting, before holding any key. */
	memory_request(request, dir, tdb, false);
	memory_available = need - 1;
	errno = 0;
	CHECK(memory_read(frame, &multi, request, false) == -1 && errno == ENOMEM);
	CHECK(multi.short_of_memory && multi.sources[0].scan.num_tdb_keys == 0 &&
	      multi.sources[0].scan.tdb_keys == NULL);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));
	/* TDB refuses a second open of a file this process holds. */
	TALLOC_FREE(multi.sources[0].scan.db);
	/* Exactly enough: every record, in an array of exactly their count. */
	memory_available = need;
	CHECK(memory_read(frame, &multi, request, false) == 0 && !multi.short_of_memory);
	CHECK(multi.total_keys == MEMORY_TEST_KEYS && multi.sources[0].scan.num_tdb_keys == MEMORY_TEST_KEYS);
	CHECK(multi.sources[0].scan.tdb_keys_capacity == MEMORY_TEST_KEYS && multi.sources[0].coverage != NULL);
	CHECK(talloc_array_length(multi.sources[0].scan.tdb_keys) == MEMORY_TEST_KEYS);
	/* The report gives deploy the memory the keys were held against. */
	{
		struct tc_counts counts = {0};
		char expected[64];
		report_multi = &multi; report_counts = &counts;
		snprintf(expected, sizeof(expected), "\"available_kib\":%"PRIu64",", need / 1024);
		CHECK(read_stdout_capture(print_multi_report, "", report_output, sizeof(report_output)) == 0);
		CHECK(strstr(report_output, expected) != NULL);
	}
	TALLOC_FREE(multi.sources[0].scan.db);
	/* Each pass re-arms the stall guard once per stride of records, not
	 * once per record. */
	{
		struct tc_migration scan = {.mem_ctx = frame, .multi = &multi, .tdb_path = tdb};
		scan.db = dbwrap_local_open(frame, tdb, 0, TDB_DEFAULT, O_RDONLY, 0,
					    DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
		progress_resets = 0;
		CHECK(scan.db != NULL && tc_collect_tdb_keys(&scan) == 0 && scan.num_tdb_keys == MEMORY_TEST_KEYS);
		CHECK(progress_resets == 2 * ((MEMORY_TEST_KEYS + TC_COLLECT_PROGRESS_STRIDE - 1) /
					     TC_COLLECT_PROGRESS_STRIDE));
		TALLOC_FREE(scan.db);
	}

	/* What deploy sees: the memory status for too little memory, the
	 * ordinary failure for anything else the collection refuses. */
	memory_available = 1;
	CHECK(memory_main(request, "copy") == TC_MEMORY_EXIT);
	CHECK(tc_source_stat_read(tdb, &after) == 0 && tc_source_stat_same(&before, &after));
#ifdef MEMORY_DATA_LIMIT_CASE
	/* With the kernel's answer, which has room, but a data limit too low
	 * for the keys: the allocation fails, and deploy sees the same status. */
	{
		pid_t child = fork();
		int status;
		CHECK(child >= 0);
		if (child == 0) {
			char *const args[] = {memory_program, discard_const_p(char, MEMORY_DATA_LIMIT_CASE),
					      request, NULL};
			execvp(memory_program, args);
			_exit(127);
		}
		CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
	}
#endif
	db = dbwrap_local_open(frame, malformed, 0, TDB_DEFAULT, O_RDWR | O_CREAT, 0600,
			       DBWRAP_LOCK_ORDER_2, DBWRAP_FLAG_NONE);
	CHECK(db != NULL && NT_STATUS_IS_OK(dbwrap_store(db, (TDB_DATA){.dptr = wide_key, .dsize = sizeof(wide_key)},
		(TDB_DATA){.dptr = (uint8_t *)value, .dsize = sizeof(value)}, DBWRAP_INSERT)));
	TALLOC_FREE(db);
	memory_request(request, dir, malformed, false);
	memory_available = 0;
	CHECK(memory_main(request, "copy") == 4);

	/* The kernel's own answer: what a device can spare, and no limit
	 * where the kernel does not say. */
#if defined(__NetBSD__)
	CHECK(tc_memory_available() > need && tc_memory_available() < UINT64_MAX);
#else
	CHECK(tc_memory_available() == UINT64_MAX);
#endif
	/* With it, a retire request naming every row sets the whole database
	 * aside. */
	memory_request(request, dir, tdb, true);
	CHECK(memory_read(frame, &multi, request, true) == 0);
	CHECK(tc_multi_retire(&multi) == 0 && multi.sources[0].retired == 2);
	CHECK(access(tdb, F_OK) == -1 && errno == ENOENT && access(quarantine, F_OK) == 0);

	CHECK(unlink(quarantine) == 0 && unlink(malformed) == 0 && unlink(request) == 0);
	CHECK(rmdir(dir) == 0);
	TALLOC_FREE(frame);
}

static void test_oversized(void)
{
	test_oversized_record();
	test_oversized_appledouble();
	test_oversized_multi();
}

int main(int argc, char **argv)
{
#ifdef MEMORY_DATA_LIMIT_CASE
	if (argc == 3 && strcmp(argv[1], MEMORY_DATA_LIMIT_CASE) == 0) {
		setup_logging(argv[0], DEBUG_STDERR);
		return memory_data_limit(argv[2]);
	}
	if (strchr(argv[0], '/') == NULL || realpath(argv[0], memory_program) == NULL) {
		CHECK((size_t)snprintf(memory_program, sizeof(memory_program), "%s", argv[0]) <
		      sizeof(memory_program));
	}
#endif
	CHECK(argc == 2);
	setup_logging(argv[0], DEBUG_STDERR);
	if (!strcmp(argv[1], "guard") || !strcmp(argv[1], "all")) test_guard();
	if (!strcmp(argv[1], "multi") || !strcmp(argv[1], "all")) {
		test_multi();
		test_multi_progress();
		test_multi_names_the_source_it_was_reading();
	}
	if (strcmp(argv[1], "appledouble") == 0 || strcmp(argv[1], "all") == 0) {
		test_appledouble();
	}
	if (strcmp(argv[1], "embedded_xattrs") == 0 || strcmp(argv[1], "all") == 0) {
		test_embedded_xattrs();
	}
	if (strcmp(argv[1], "resource") == 0 || strcmp(argv[1], "all") == 0) {
		test_resource();
	}
	if (strcmp(argv[1], "cleanup") == 0 || strcmp(argv[1], "all") == 0) {
		test_cleanup();
	}
	if (strcmp(argv[1], "stream_cut") == 0 || strcmp(argv[1], "all") == 0) {
		test_stream_cut();
	}
	if (strcmp(argv[1], "tdb") == 0 || strcmp(argv[1], "all") == 0) {
		test_tdb_migration();
		test_tdb_collection_failures();
		test_zero_finderinfo();
	}
	if (strcmp(argv[1], "resume") == 0 || strcmp(argv[1], "all") == 0) { test_resume(); }
	if (strcmp(argv[1], "scan") == 0 || strcmp(argv[1], "all") == 0) {
		test_scan();
		test_boundary();
	}
	if (strcmp(argv[1], "orphans") == 0 || strcmp(argv[1], "all") == 0) {
		test_orphans();
		test_fingerprint();
	}
	if (strcmp(argv[1], "errors") == 0 || strcmp(argv[1], "all") == 0) {
		test_errors();
	}
	if (strcmp(argv[1], "oversized") == 0 || strcmp(argv[1], "all") == 0) {
		test_oversized();
	}
	if (strcmp(argv[1], "long_names") == 0 || strcmp(argv[1], "all") == 0) {
		test_long_sidecar_names();
	}
	if (strcmp(argv[1], "folder_forks") == 0 || strcmp(argv[1], "all") == 0) {
		test_folder_forks();
	}
	if (strcmp(argv[1], "drop_verified") == 0 || strcmp(argv[1], "all") == 0) {
		test_drop_verified();
	}
	if (strcmp(argv[1], "skips") == 0 || strcmp(argv[1], "all") == 0) {
		test_skip_examples();
		test_skip_on_open();
		test_skips();
	}
	if (strcmp(argv[1], "memory") == 0 || strcmp(argv[1], "all") == 0) test_memory();
	if (strcmp(argv[1], "hfs") == 0 || strcmp(argv[1], "all") == 0) {
		test_hfs();
	}
	if (strcmp(argv[1], "multi") != 0 &&
	    strcmp(argv[1], "guard") != 0 &&
	    strcmp(argv[1], "all") != 0 &&
	    strcmp(argv[1], "appledouble") != 0 &&
	    strcmp(argv[1], "embedded_xattrs") != 0 &&
	    strcmp(argv[1], "resource") != 0 &&
	    strcmp(argv[1], "cleanup") != 0 &&
	    strcmp(argv[1], "stream_cut") != 0 &&
	    strcmp(argv[1], "tdb") != 0 &&
	    strcmp(argv[1], "errors") != 0 &&
	    strcmp(argv[1], "oversized") != 0 &&
	    strcmp(argv[1], "long_names") != 0 &&
	    strcmp(argv[1], "folder_forks") != 0 &&
	    strcmp(argv[1], "drop_verified") != 0 &&
	    strcmp(argv[1], "skips") != 0 &&
	    strcmp(argv[1], "hfs") != 0 &&
	    strcmp(argv[1], "memory") != 0 &&
	    strcmp(argv[1], "resume") != 0 &&
	    strcmp(argv[1], "orphans") != 0 &&
	    strcmp(argv[1], "scan") != 0)
	{
		CHECK(false);
	}
	CHECK(!talloc_stackframe_exists());
	_exit(0);
}
