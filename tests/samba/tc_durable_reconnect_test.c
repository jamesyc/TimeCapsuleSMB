/* Run the real recreate callback, NDR parsing and record locks. Process
 * liveness is controlled. The wait for a live open is the create's deferral
 * (smb2_create.c), so recreate itself must answer at once. */
/* Give the included translation unit private export names: the linked Samba
 * server library also contains its ordinary, uninstrumented copy. */
#define smbXsrv_open_global_parse_record regression_smbXsrv_open_global_parse_record
#define smbXsrv_open_global_lookup regression_smbXsrv_open_global_lookup
#define smbXsrv_open_global_traverse_per_rec_persistent_read regression_smbXsrv_open_global_traverse_per_rec_persistent_read
#define smbXsrv_open_global_wipe regression_smbXsrv_open_global_wipe
#define smbXsrv_open_global_init regression_open_global_init
#define smbXsrv_open_create regression_open_create
#define smbXsrv_open_update regression_open_update
#define smbXsrv_open_close regression_open_close
#define smb1srv_open_table_init regression_smb1_table_init
#define smb1srv_open_lookup regression_smb1_lookup
#define smb2srv_open_table_init regression_smb2_table_init
#define smb2srv_open_lookup regression_smb2_lookup
#define smbXsrv_open_purge_replay_cache regression_purge_replay_cache
#define smbXsrv_open_set_replay_cache regression_set_replay_cache
#define smb2srv_open_lookup_replay_cache regression_lookup_replay_cache
#define smb2srv_open_recreate regression_open_recreate
#define smbXsrv_open_global_traverse regression_open_global_traverse
#define smbXsrv_open_cleanup regression_open_cleanup
#define smbXsrv_replay_cleanup regression_replay_cleanup
#define vfs_default_durable_cookie regression_durable_cookie
#define vfs_default_durable_disconnect regression_durable_disconnect
#define vfs_default_durable_reconnect regression_durable_reconnect
#define rename_open_files_below regression_rename_open_files_below
#define msg_file_was_renamed regression_msg_file_was_renamed
#include "includes.h"
#include "smbd/smbd.h"
#include "smbd/globals.h"
#include "dbwrap/dbwrap.h"
#include "dbwrap/dbwrap_rbt.h"
#include "lib/util/server_id.h"
#include "lib/util/idtree.h"
#include "lib/util/util_tdb.h"
#include "lib/util/time_basic.h"
#include "librpc/gen_ndr/ndr_smbXsrv.h"
#include "libcli/security/security.h"
#include "messages.h"
#include "librpc/gen_ndr/ndr_open_files.h"
#include "serverid.h"
#ifdef HAVE_PTHREAD
#error These regressions must exercise the no-pthread appliance build.
#endif

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #x); exit(90); } } while (0)
static unsigned lock_depth, attempts;
static bool fail_db;
static struct db_context *database;
static TDB_DATA record_key;
/* 4.25 serializes global records with the version-1 schema. */
static struct smbXsrv_open_global record;

static void write_record(void)
{
	DATA_BLOB blob = data_blob_null;
	struct smbXsrv_open_globalB value = {.version = SMBXSRV_VERSION_1};
	value.info.info1 = &record;
	CHECK(NDR_ERR_CODE_IS_SUCCESS(ndr_push_struct_blob(&blob, NULL, &value,
		(ndr_push_flags_fn_t)ndr_push_smbXsrv_open_globalB)));
	CHECK(NT_STATUS_IS_OK(dbwrap_store(database, record_key,
		make_tdb_data(blob.data, blob.length), TDB_REPLACE)));
	TALLOC_FREE(blob.data);
}

static NTSTATUS observed_do_locked(struct db_context *db, TDB_DATA key,
	void (*fn)(struct db_record *, TDB_DATA, void *), void *data)
{
	NTSTATUS status;
	attempts++;
	if (fail_db) return NT_STATUS_INTERNAL_DB_CORRUPTION;
	CHECK(lock_depth == 0);
	lock_depth++;
	status = dbwrap_do_locked(db, key, fn, data);
	lock_depth--;
	return status;
}

/* Set by the live_self case: an open this process (pid 456) still holds. */
static bool self_live;

static bool live_process(const struct server_id *id)
{
	return id->pid == 123 || (self_live && id->pid == 456);
}

static struct server_id current_process(const struct messaging_context *ctx)
{
	struct server_id result = {.pid = 456};
	(void)ctx;
	return result;
}

#define dbwrap_do_locked observed_do_locked
#define serverid_exists live_process
#define messaging_server_id current_process
#define smbXsrv_version_global_current() SMBXSRV_VERSION_1
#include "../smbd/smbXsrv_open.c"
#undef dbwrap_do_locked
#undef messaging_server_id

/*
 * The smbd parent's wait for a new scavenger's hello (patch 0075), cut from
 * the patched scavenger.c (tests/samba/run.py stage): it must not block the
 * parent for good, so a child that never says hello is killed after the
 * timeout. Each case sets the limit: a slow host or device only makes the
 * silent case longer, and the others get a limit they never come near, so
 * no case depends on how fast the child is scheduled.
 */
static int tc_hello_seconds;
#define SCAVENGER_HELLO_TIMEOUT_SECONDS tc_hello_seconds
#include "../../lib/util/select.h"
#include "../../lib/util/sys_rw_data.h"
#include "tc_scavenger_hello.inc"

static int scavenger_hello(const char *name)
{
	struct server_id sent = {.pid = 4321, .task_id = 7}, got = {0};
	struct timeval start;
	int fds[2], status;
	double took;
	bool ok;
	pid_t pid;

	tc_hello_seconds = strcmp(name, "scavenger_hello_silent") ? 120 : 3;
	CHECK(socketpair(AF_UNIX, SOCK_STREAM, 0, fds) == 0);
	pid = fork();
	CHECK(pid >= 0);
	if (pid == 0) {
		close(fds[0]);
		if (!strcmp(name, "scavenger_hello_sent")) {
			_exit(write(fds[1], &sent, sizeof(sent)) == sizeof(sent) ? 0 : 1);
		}
		if (!strcmp(name, "scavenger_hello_silent")) {
			for (;;) pause();	/* holds its end open and says nothing */
		}
		if (!strcmp(name, "scavenger_hello_half")) {
			/* Half a hello, then its end closed while it keeps running. */
			if (write(fds[1], &sent, sizeof(sent) / 2) != sizeof(sent) / 2) _exit(1);
			close(fds[1]);
			for (;;) pause();
		}
		_exit(0);			/* scavenger_hello_exited: no hello */
	}
	close(fds[1]);
	GetTimeOfDay(&start);
	ok = scavenger_wait_hello(fds[0], pid, &got);
	took = timeval_elapsed(&start);
	CHECK(waitpid(pid, &status, 0) == pid);
	close(fds[0]);
	if (!strcmp(name, "scavenger_hello_sent")) {
		CHECK(ok && server_id_equal(&got, &sent));
		CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
	} else if (!strcmp(name, "scavenger_hello_silent")) {
		/* Given up after the timeout, and the child killed. */
		CHECK(!ok && took >= tc_hello_seconds - 0.1);
		CHECK(WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL);
	} else if (!strcmp(name, "scavenger_hello_half")) {
		/* A short read: no wait for the timeout, and the child killed. */
		CHECK(!ok && took < tc_hello_seconds / 2);
		CHECK(WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL);
	} else {
		/* The child's end closed: no wait for the timeout. The kill that
		 * follows the short read may reach the child before its exit
		 * completes. */
		CHECK(!strcmp(name, "scavenger_hello_exited"));
		CHECK(!ok && took < tc_hello_seconds / 2);
		CHECK((WIFEXITED(status) && WEXITSTATUS(status) == 0) ||
		      (WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL));
	}
	printf("PASS %s\n", name);
	return 0;
}

/*
 * The scavenger's walk after an unclean exit (patch 0077), cut from the
 * patched scavenger.c (tests/samba/run.py stage), over the real
 * smbXsrv_open.c traverse callback. It must release exactly the opens whose
 * smbd is gone (pid 789; 123 is live), and leave live, disconnected and
 * persistent opens and replay records alone, and count only the opens
 * scavenger_cleanup() removed. scavenger_cleanup() is recorded for the
 * walk; the cleanup_* cases run the real one, cut from the same file, over
 * the real smbXsrv_open_cleanup(), with the share mode cleanup recorded.
 */
struct scavenger_message;
static bool rescan_cleanup(const struct scavenger_message *msg);
static NTSTATUS rescan_traverse(
	int (*fn)(struct db_record *rec, struct smbXsrv_open_global *global,
		  TDB_DATA *rc_open_global_key, void *private_data),
	void *private_data)
{
	struct smbXsrv_open_global_traverse_state state = {.fn = fn, .private_data = private_data};
	int count = 0;
	return dbwrap_traverse_read(database, smbXsrv_open_global_traverse_fn, &state, &count);
}
#define scavenger_cleanup rescan_cleanup
#undef smbXsrv_open_global_traverse
#define smbXsrv_open_global_traverse rescan_traverse
#include "tc_scavenger_rescan.inc"
#undef smbXsrv_open_global_traverse
#undef scavenger_cleanup

static unsigned share_mode_cleanups;

static bool recorded_share_mode_cleanup(struct file_id fid, uint64_t open_persistent_id,
					uint32_t name_hash)
{
	(void)fid;
	(void)name_hash;
	CHECK(open_persistent_id == 8);
	share_mode_cleanups++;
	return true;
}
#define share_mode_cleanup_disconnected recorded_share_mode_cleanup
#include "tc_scavenger_cleanup.inc"
#undef share_mode_cleanup_disconnected

static uint64_t rescan_cleaned[8];
static unsigned rescan_cleaned_count;
/* An open whose cleanup finds nothing to remove: its smbd exited cleanly
 * after the walk, or a timer removed it meanwhile. */
static uint64_t rescan_already_gone;

static bool rescan_cleanup(const struct scavenger_message *msg)
{
	CHECK(rescan_cleaned_count < 8);
	rescan_cleaned[rescan_cleaned_count++] = msg->open_persistent_id;
	return msg->open_persistent_id != rescan_already_gone;
}

static int compare_ids(const void *a, const void *b)
{
	uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
	return (x > y) - (x < y);
}

/* Store an open record with id and owner, and its replay record. */
static void store_open(uint32_t id, uint64_t pid, bool disconnected, bool persistent)
{
	struct smbXsrv_open_global_key_buf key_buf;
	struct smbXsrv_open_replay_cache_key_buf rc_buf;
	struct GUID create_guid = {.time_low = id};
	TDB_DATA rc_key, value;

	record = (struct smbXsrv_open_global) {
		.open_global_id = id, .open_persistent_id = id, .durable = true,
		.persistent = persistent, .server_id = {.pid = pid},
		.client_guid = {.time_low = 11}, .create_guid = create_guid,
		.open_owner = global_sid_System, .durable_timeout_msec = 300000,
	};
	if (disconnected) {
		server_id_set_disconnected(&record.server_id);
		record.disconnect_time = timeval_to_nttime(&(struct timeval){.tv_sec = time(NULL)});
	}
	record_key = smbXsrv_open_global_id_to_key(id, &key_buf);
	write_record();
	rc_key = smbXsrv_open_replay_cache_key(&record.client_guid, &create_guid, &rc_buf);
	value = smbXsrv_open_global_id_to_key(id, &key_buf);
	CHECK(NT_STATUS_IS_OK(dbwrap_store(database, rc_key, value, TDB_REPLACE)));
}

static bool open_stored(uint32_t id)
{
	struct smbXsrv_open_global_key_buf key_buf;
	return dbwrap_exists(database, smbXsrv_open_global_id_to_key(id, &key_buf));
}

static bool replay_stored(uint32_t id)
{
	struct smbXsrv_open_replay_cache_key_buf rc_buf;
	struct GUID client_guid = {.time_low = 11}, create_guid = {.time_low = id};
	return dbwrap_exists(database, smbXsrv_open_replay_cache_key(&client_guid, &create_guid, &rc_buf));
}

static int rescan_case(const char *name)
{
	TALLOC_CTX *frame = talloc_stackframe();
	NTSTATUS status;

	setup_logging("tc_durable_reconnect_test", DEBUG_STDERR);
	alarm(10);
	database = db_open_rbt(frame);
	CHECK(database != NULL);
	smbXsrv_open_global_db_ctx = database;
	if (!strcmp(name, "rescan_dead_owners")) {
		store_open(7, 123, false, false);	/* live owner */
		store_open(8, 789, false, false);	/* its smbd died */
		store_open(12, 789, false, false);	/* the same smbd's next open */
		store_open(13, 123, false, false);	/* the live owner's next open */
		store_open(9, 0, true, false);		/* disconnected, left to its timer */
		store_open(10, 789, false, true);	/* persistent: cleanup_ph()'s */
		store_open(11, 790, false, false);	/* another dead smbd */
		rescan_already_gone = 12;
		CHECK(scavenger_rescan() == 2);
		CHECK(rescan_cleaned_count == 3);
		qsort(rescan_cleaned, rescan_cleaned_count, sizeof(rescan_cleaned[0]), compare_ids);
		CHECK(rescan_cleaned[0] == 8 && rescan_cleaned[1] == 11 && rescan_cleaned[2] == 12);
	} else if (!strcmp(name, "rescan_nothing_dead")) {
		store_open(7, 123, false, false);
		store_open(9, 0, true, false);
		CHECK(scavenger_rescan() == 0);
		CHECK(rescan_cleaned_count == 0);
	} else if (!strcmp(name, "cleanup_dead_owner")) {
		/* What the rescan's scavenger_cleanup() does to such an open. */
		store_open(8, 789, false, false);
		status = smbXsrv_open_cleanup(8);
		CHECK(NT_STATUS_IS_OK(status));
		CHECK(!open_stored(8) && !replay_stored(8));
	} else if (!strcmp(name, "cleanup_file_id") || !strcmp(name, "cleanup_zero_file_id")) {
		/* scavenger_cleanup() removes a dead owner's record either way;
		 * only a real file id leads to a share mode entry. A non-durable
		 * open of a file it created keeps the zero id. */
		struct scavenger_message msg = {.open_persistent_id = 8};
		bool zero = !strcmp(name, "cleanup_zero_file_id");
		if (!zero) msg.file_id = (struct file_id){.devid = 1, .inode = 2};
		store_open(8, 789, false, false);
		CHECK(scavenger_cleanup(&msg));
		CHECK(!open_stored(8) && !replay_stored(8));
		CHECK(share_mode_cleanups == (zero ? 0u : 1u));
	} else {
		/* A live open answers CANNOT_DELETE and keeps everything. */
		CHECK(!strcmp(name, "cleanup_live_owner"));
		store_open(7, 123, false, false);
		status = smbXsrv_open_cleanup(7);
		CHECK(NT_STATUS_EQUAL(status, NT_STATUS_CANNOT_DELETE));
		CHECK(open_stored(7) && replay_stored(7));
	}
	CHECK(lock_depth == 0);
	smbXsrv_open_global_db_ctx = NULL;
	TALLOC_FREE(frame);
	printf("PASS %s\n", name);
	return 0;
}

/*
 * A durable reconnect's byte-range lock steps, cut from the patched brlock.c
 * (tests/samba/run.py stage): the real locked-record wrapper
 * share_mode_do_locked_brl_fn() reads br_lck, hands it to the callback, which
 * does what vfs_default_durable_reconnect_fn() does with it, then stores it
 * if it changed and frees it. The record parse and store are the real ones,
 * over an rbt database; this process is pid 456.
 */
static struct db_context *brlock_db;
static unsigned brlock_wakeups;

static void brlock_wakeup(struct file_id id)
{
	(void)id;
	brlock_wakeups++;
}
#define brl_reconnect_disconnected regression_brl_reconnect_disconnected
#define brl_drop_reconnected regression_brl_drop_reconnected
#define share_mode_wakeup_waiters brlock_wakeup
#define lp_locking(params) true
#define messaging_server_id current_process
#include "tc_brlock_reconnect.inc"
#undef messaging_server_id
#undef lp_locking

static TDB_DATA brlock_key(files_struct *fsp)
{
	return make_tdb_data((uint8_t *)&fsp->file_id, sizeof(fsp->file_id));
}

/* The record byte_range_lock_flush() writes: version, then the locks. */
static void brlock_store(files_struct *fsp, const struct lock_struct *locks, unsigned count)
{
	uint8_t data[sizeof(uint32_t) + 2 * sizeof(*locks)];
	CHECK(count <= 2);
	PUSH_BE_U32(data, 0, SHARE_MODE_DATA_VERSION_1);
	memcpy(data + sizeof(uint32_t), locks, count * sizeof(*locks));
	CHECK(NT_STATUS_IS_OK(dbwrap_store(brlock_db, brlock_key(fsp),
		make_tdb_data(data, sizeof(uint32_t) + count * sizeof(*locks)), 0)));
}

static TDB_DATA brlock_record(TALLOC_CTX *ctx, files_struct *fsp)
{
	TDB_DATA stored = {0};
	NTSTATUS status = dbwrap_fetch(brlock_db, ctx, brlock_key(fsp), &stored);
	CHECK(NT_STATUS_IS_OK(status) || NT_STATUS_EQUAL(status, NT_STATUS_NOT_FOUND));
	return stored;
}

struct brlock_reconnect_case {
	files_struct *fsp;
	bool later_failure, reconnected;
};

/* vfs_default_durable_reconnect_fn(): take the handle's locks over, and give
 * them up at its fail: label when a later step (the cookie) fails. */
static void brlock_reconnect_cb(struct share_mode_lock *lck,
	struct byte_range_lock *br_lck, void *private_data)
{
	struct brlock_reconnect_case *c = private_data;
	(void)lck;
	CHECK(br_lck && br_lck->fsp == c->fsp);
	c->reconnected = brl_reconnect_disconnected(c->fsp, br_lck);
	if (c->reconnected && c->later_failure) {
		brl_drop_reconnected(c->fsp, br_lck);
	}
}

static int brlock_reconnect(const char *name)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct smbd_server_connection sconn = {0};
	connection_struct conn = {.cnum = 5, .sconn = &sconn};
	struct smbXsrv_open_global global = {.open_persistent_id = 7, .durable = true};
	struct smbXsrv_open op = {.global = &global};
	files_struct fsp = {.conn = &conn, .op = &op, .fnum = 77,
		.file_id = {.devid = 1, .inode = 42}};
	struct brlock_reconnect_case c = {.fsp = &fsp,
		.later_failure = !strcmp(name, "brlock_reconnect_dropped")};
	struct share_mode_do_locked_brl_state state = {
		.cb = brlock_reconnect_cb, .cb_data = &c, .fsp = &fsp, .status = NT_STATUS_OK};
	/* The handle's own lock, as brl_mark_disconnected() left it. */
	struct lock_struct own = {
		.context = {.smblctx = 7, .tid = TID_FIELD_INVALID},
		.start = 10, .size = 1, .fnum = FNUM_FIELD_INVALID,
		.lock_type = WRITE_LOCK, .lock_flav = WINDOWS_LOCK,
	};
	/* Another open's lock on the file, here a live one of this smbd
	 * (fnum 78). A durable reconnect fails on it and must leave it. */
	struct lock_struct other = {
		.context = {.smblctx = 8, .tid = 5, .pid = {.pid = 456}},
		.start = 20, .size = 1, .fnum = 78,
		.lock_type = WRITE_LOCK, .lock_flav = WINDOWS_LOCK,
	};
	struct lock_struct locks[2];
	bool foreign = !strncmp(name, "brlock_reconnect_foreign", 24);
	unsigned count = 1;
	TDB_DATA before, after;
	struct lock_struct kept;

	CHECK(frame);
	fsp.fsp_flags.can_lock = true;
	brlock_db = db_open_rbt(frame);
	CHECK(brlock_db);
	server_id_set_disconnected(&own.context.pid);
	locks[0] = own;
	if (foreign) {
		/* Both orders: the reconnect must not depend on where it meets it. */
		bool other_first = !strcmp(name, "brlock_reconnect_foreign_first");
		locks[other_first ? 0 : 1] = other;
		locks[other_first ? 1 : 0] = own;
		count = 2;
	}
	brlock_store(&fsp, locks, count);
	before = brlock_record(frame, &fsp);

	/* The wrapper frees br_lck after the callback, so a callee that frees
	 * it too fails here (talloc's double-free check, ASan on the host). */
	share_mode_do_locked_brl_fn(NULL, &state);
	CHECK(NT_STATUS_IS_OK(state.status));
	CHECK(c.reconnected == !foreign);
	after = brlock_record(frame, &fsp);

	if (foreign) {
		/* Refused before anything changed: nothing stored, no waiter woken. */
		CHECK(brlock_wakeups == 0);
		CHECK(after.dsize == before.dsize && memcmp(after.dptr, before.dptr, before.dsize) == 0);
		CHECK(fsp.current_lock_count == 0);
	} else if (c.later_failure) {
		/* Taken over, then given up with the failed reconnect: no record. */
		CHECK(brlock_wakeups == 1);
		CHECK(after.dptr == NULL);
		CHECK(fsp.current_lock_count == 0);
	} else {
		/* Taken over by this smbd's new handle. */
		CHECK(brlock_wakeups == 1);
		CHECK(after.dsize == sizeof(uint32_t) + sizeof(struct lock_struct));
		CHECK(PULL_BE_U32(after.dptr, 0) == SHARE_MODE_DATA_VERSION_1);
		/* The locks follow a 4-byte version: copy, they are not aligned. */
		memcpy(&kept, after.dptr + sizeof(uint32_t), sizeof(kept));
		CHECK(kept.context.pid.pid == 456 && kept.context.tid == 5);
		CHECK(kept.fnum == 77 && kept.context.smblctx == 7 && kept.start == 10);
		CHECK(fsp.current_lock_count == 1);
	}
	TALLOC_FREE(frame);
	printf("PASS %s\n", name);
	return 0;
}

/* Execute both production rename helpers with real fsp names and file IDs.
 * Only share-mode locking/notifications are observed; name hashes and stat
 * preservation use Samba's own fsp_set_smb_fname(). */
static bool rename_lock_held, fail_rename_copy, fail_rename_stat;
static unsigned renamed_records;
/* A rename message runs wherever the last request left the working directory;
 * msg_file_was_renamed() must change into the share root before the helper
 * stats names relative to it. */
static bool rename_by_message, fail_rename_chdir;
static const connection_struct *rename_cwd;
static int rename_chdir(connection_struct *conn)
{
	if (fail_rename_chdir) { errno = EACCES; return -1; }
	rename_cwd = conn;
	return 0;
}
static const char *renamed_prefix = "dest space/";
static int rename_unlock(void *p)
{
	(void)p; CHECK(rename_lock_held); rename_lock_held = false; return 0;
}
static struct share_mode_lock *rename_lock(TALLOC_CTX *ctx, struct file_id id)
{
	void *p;
	CHECK(!rename_lock_held);
	if (id.inode == 9) return NULL; /* internal pathref */
	p = talloc_new(ctx); CHECK(p);
	rename_lock_held = true;
	talloc_set_destructor(p, rename_unlock);
	return (struct share_mode_lock *)p;
}
static bool rename_record(struct messaging_context *msg, struct share_mode_lock *lck,
	struct file_id id, const char *service, uint32_t old_hash, uint32_t new_hash,
	const struct smb_filename *name)
{
	(void)msg; (void)lck; (void)service;
	CHECK(rename_lock_held && old_hash != new_hash && new_hash != 0);
	CHECK(id.inode >= 1 && id.inode <= 3);
	CHECK(strncmp(name->base_name, renamed_prefix, strlen(renamed_prefix)) == 0);
	renamed_records++;
	return true;
}
static struct smb_filename *rename_copy(TALLOC_CTX *ctx, const struct smb_filename *name)
{
	return fail_rename_copy ? NULL : cp_smb_filename(ctx, name);
}
/* Destination lookup is an independent filesystem observation: a freshly
 * opened replacement may have the same old pathname, but a different inode. */
static int rename_stat(connection_struct *conn, const files_struct *dir,
	const struct smb_filename *name, SMB_STRUCT_STAT *st, int flags)
{
	const char *suffix = name->base_name + strlen(renamed_prefix);
	CHECK(dir == conn->cwd_fsp && name->stream_name == NULL && flags == 0);
	CHECK(!rename_by_message || rename_cwd == conn);
	if (fail_rename_stat) { errno = EIO; return -1; }
	ZERO_STRUCTP(st);
	if (!strcmp(suffix, "sub/band")) st->st_ex_ino = 1;
	else if (!strcmp(suffix, "sub")) st->st_ex_ino = 3;
	else { CHECK(!strcmp(suffix, "ref")); st->st_ex_ino = 9; }
	return 0;
}
static struct file_id rename_stat_id(connection_struct *conn, const SMB_STRUCT_STAT *st)
{
	(void)conn;
	return (struct file_id){.inode = st->st_ex_ino};
}
#undef SMB_VFS_FSTATAT
#define SMB_VFS_FSTATAT rename_stat
#define vfs_file_id_from_sbuf rename_stat_id
#define get_existing_share_mode_lock rename_lock
#define rename_share_filename rename_record
#define cp_smb_filename rename_copy
#define vfs_ChDir_shareroot rename_chdir
#include "tc_rename_open_files.inc"
#include "tc_rename_message.inc"
#undef vfs_ChDir_shareroot
#undef get_existing_share_mode_lock
#undef rename_share_filename
#undef cp_smb_filename

static files_struct *rename_fsp(connection_struct *conn, const char *name,
	const char *stream, unsigned inode)
{
	files_struct *fsp = talloc_zero(conn, files_struct);
	struct smb_filename *fname = synthetic_smb_fname(fsp, name, stream, NULL, 0, 0);
	CHECK(fsp && fname);
	fsp->conn = conn;
	fsp->file_id.inode = inode;
	CHECK(fsp_set_smb_fname(fsp, fname));
	fsp->fsp_name->st.st_ex_size = 123;
	fsp->next = conn->sconn->files;
	conn->sconn->files = fsp;
	return fsp;
}

static int rename_descendants(const char *which)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct smbd_server_connection *sconn = talloc_zero(frame, struct smbd_server_connection);
	connection_struct *conn = talloc_zero(frame, connection_struct);
	connection_struct *other = talloc_zero(frame, connection_struct);
	struct smb_filename src = {.base_name = "./SOURCE"}, dst = {.base_name = "./dest space"};
	files_struct *band, *duplicate, *stream, *folder, *neighbor, *foreign, *ref, *alias;
	files_struct *replacement = NULL;
	uint32_t original_hash;
	const char *prefix = "source", *destination = "dest space";
	char *band_name, *folder_name, *ref_name, *new_band, *new_folder, *new_ref;
	bool no_change = !strcmp(which, "rename_case_sensitive") ||
		!strcmp(which, "rename_message_other_share") || !strcmp(which, "rename_stat_failure") ||
		!strcmp(which, "rename_message_chdir_failure");
	char work[] = "tc-rename-XXXXXX", data[5] = {0};
	int here = open(".", O_RDONLY), fd;
	struct stat st;
	NTSTATUS status;
	CHECK(frame && sconn && conn && other && here != -1);
	conn->sconn = other->sconn = sconn;
	sconn->connections = conn;
	conn->next = other;
	if (!strcmp(which, "rename_unicode")) prefix = "café";
	if (!strcmp(which, "rename_emoji")) prefix = "folder😀";
	if (strcmp(prefix, "source") != 0) src.base_name = talloc_asprintf(frame, "./%s", prefix);
	if (!strcmp(which, "rename_case_only")) {
		src.base_name = "./source";
		dst.base_name = "./SOURCE";
		destination = "SOURCE";
		renamed_prefix = "SOURCE/";
	}
	new_band = talloc_asprintf(frame, "%s/sub/band", destination);
	new_folder = talloc_asprintf(frame, "%s/sub", destination);
	new_ref = talloc_asprintf(frame, "%s/ref", destination);
	CHECK(new_band && new_folder && new_ref);
	band_name = talloc_asprintf(frame, "%s/sub/band", prefix);
	folder_name = talloc_asprintf(frame, "%s/sub", prefix);
	ref_name = talloc_asprintf(frame, "./%s/ref", prefix);
	CHECK(band_name && folder_name && ref_name && src.base_name);
	conn->case_sensitive = !strncmp(which, "rename_case_sensitive", 21);
	if (!strcmp(which, "rename_case_sensitive_match")) src.base_name = "./source";
	conn->connectpath = talloc_strdup(conn, "/share");
	other->connectpath = talloc_strdup(other, "/elsewhere");
	band = rename_fsp(conn, band_name, NULL, 1);
	duplicate = rename_fsp(conn, band_name, NULL, 1);
	alias = rename_fsp(conn, "outside-link", NULL, 1);
	stream = rename_fsp(conn, band_name, ":AFP_AfpInfo", 2);
	folder = rename_fsp(conn, folder_name, NULL, 3);
	neighbor = rename_fsp(conn, "source-other/band", NULL, 4);
	foreign = rename_fsp(other, band_name, NULL, 5);
	ref = rename_fsp(conn, ref_name, NULL, 9);
	stream->base_fsp = band;
	if (!strcmp(which, "rename_message_reused_path"))
		replacement = rename_fsp(conn, band_name, NULL, 44);
	fail_rename_stat = !strcmp(which, "rename_stat_failure");
	original_hash = band->name_hash;
	fail_rename_copy = !strcmp(which, "rename_allocation_failure");
	if (!strncmp(which, "rename_message", 14)) {
		struct file_rename_message msg = {
			.servicepath = !strcmp(which, "rename_message_other_share") ? "/missing" : conn->connectpath,
			.base_name = dst.base_name,
			.old_base_name = src.base_name,
		};
		DATA_BLOB blob = data_blob_null;
		CHECK(NDR_ERR_CODE_IS_SUCCESS(ndr_push_struct_blob(&blob, frame, &msg,
			(ndr_push_flags_fn_t)ndr_push_file_rename_message)));
		rename_by_message = true;
		fail_rename_chdir = !strcmp(which, "rename_message_chdir_failure");
		/* The last request left the working directory on another share. */
		rename_cwd = other;
		msg_file_was_renamed(NULL, sconn, MSG_SMB_FILE_RENAME,
			(struct server_id){.pid = 999}, &blob);
		status = NT_STATUS_OK;
	} else {
		status = rename_open_files_below(conn, &src, &dst);
	}
	if (fail_rename_copy || no_change) {
		CHECK(NT_STATUS_EQUAL(status, fail_rename_copy ? NT_STATUS_NO_MEMORY : NT_STATUS_OK));
		CHECK(!strcmp(band->fsp_name->base_name, band_name));
		CHECK(renamed_records == 0 && !rename_lock_held);
	} else {
		CHECK(NT_STATUS_IS_OK(status));
		CHECK(!strcmp(band->fsp_name->base_name, new_band));
		CHECK(!strcmp(duplicate->fsp_name->base_name, band->fsp_name->base_name));
		CHECK(!strcmp(stream->fsp_name->base_name, band->fsp_name->base_name));
		CHECK(!strcmp(stream->fsp_name->stream_name, ":AFP_AfpInfo"));
		CHECK(!strcmp(folder->fsp_name->base_name, new_folder));
		CHECK(!strcmp(ref->fsp_name->base_name, new_ref));
		CHECK(band->name_hash != original_hash && band->name_hash == duplicate->name_hash);
		CHECK(band->fsp_name->st.st_ex_size == 123 && duplicate->fsp_name->st.st_ex_size == 123);
		CHECK(renamed_records == 3 && !rename_lock_held);
		/* The name still locates the same file after closing its descriptor,
		 * exactly what the appliance's post-close durable stat needs. */
		CHECK(mkdtemp(work) != NULL && chdir(work) == 0);
		CHECK(mkdir(prefix, 0700) == 0 && mkdir(folder_name, 0700) == 0);
		fd = open(band_name, O_CREAT|O_RDWR, 0600); CHECK(fd != -1);
		CHECK(write(fd, "band", 4) == 4 && fstat(fd, &st) == 0);
		CHECK(rename(prefix, destination) == 0 && close(fd) == 0);
		fd = open(band->fsp_name->base_name, O_RDONLY); CHECK(fd != -1);
		CHECK(read(fd, data, 4) == 4 && !strcmp(data, "band"));
		CHECK(close(fd) == 0 && unlink(band->fsp_name->base_name) == 0);
		CHECK(rmdir(new_folder) == 0 && rmdir(destination) == 0);
		CHECK(fchdir(here) == 0 && rmdir(work) == 0);
	}
	CHECK(!strcmp(neighbor->fsp_name->base_name, "source-other/band"));
	CHECK(!strcmp(foreign->fsp_name->base_name, band_name));
	CHECK(!strcmp(alias->fsp_name->base_name, "outside-link"));
	if (replacement != NULL) CHECK(!strcmp(replacement->fsp_name->base_name, band_name));
	close(here);
	TALLOC_FREE(frame);
	printf("PASS %s\n", which);
	return 0;
}

/*
 * Which durable opens outlive their connection (patch 0090): durable.c itself,
 * up to where it would mark the open disconnected.
 */
static uint32_t disconnect_lease;
static bool disconnect_kept;

static uint32_t disconnect_lease_type(struct files_struct *fsp)
{
	(void)fsp;
	return disconnect_lease;
}

static NTSTATUS disconnect_do_locked(struct files_struct *fsp, share_mode_do_locked_brl_fn_t fn, void *data)
{
	CHECK(fsp != NULL && fn != NULL && data != NULL);
	disconnect_kept = true;
	return NT_STATUS_CANCELLED;
}

#define fsp_lease_type disconnect_lease_type
#define share_mode_do_locked_brl disconnect_do_locked
#include "../smbd/durable.c"
#undef fsp_lease_type
#undef share_mode_do_locked_brl

static int disconnect_leases(void)
{
	const uint32_t r = SMB2_LEASE_READ, w = SMB2_LEASE_WRITE, h = SMB2_LEASE_HANDLE;
	const struct {
		const char *what;
		uint32_t lease;
		unsigned locks;
		bool delete_on_close;
		mode_t mode;
		bool kept;
	} opens[] = {
		{"every caching", r|w|h, 0, false, S_IFREG, true},
		{"no write caching", r|h, 0, false, S_IFREG, true},
		/* Another client's open was refused: Time Machine's lock file. */
		{"no handle caching", r|w, 0, false, S_IFREG, true},
		{"no handle caching, byte lock held", r|w, 1, false, S_IFREG, true},
		/* Another client may have the data open. */
		{"read caching only", r, 0, false, S_IFREG, false},
		{"no caching", 0, 0, false, S_IFREG, false},
		/* As upstream, whatever the caching. */
		{"byte lock held without write caching", r|h, 1, false, S_IFREG, false},
		{"deleted on close", r|w|h, 0, true, S_IFREG, false},
		{"no handle caching, deleted on close", r|w, 0, true, S_IFREG, false},
		{"a folder", r|w, 0, false, S_IFDIR, false},
	};
	TALLOC_CTX *frame = talloc_stackframe();
	size_t i;

	for (i = 0; i < ARRAY_SIZE(opens); i++) {
		struct smbXsrv_open_global global = {.durable = true};
		struct smbXsrv_open op = {.global = &global};
		struct smb_filename name = {.base_name = discard_const_p(char, "lock"),
			.st = {.st_ex_nlink = 1, .st_ex_mode = opens[i].mode | 0600}};
		struct connection_struct conn = {0};
		struct files_struct fsp = {.op = &op, .conn = &conn, .fsp_name = &name,
			.file_id = {.devid = 1, .inode = 2}, .current_lock_count = opens[i].locks};
		struct vfs_default_durable_cookie cookie = {.id = fsp.file_id, .servicepath = "", .base_name = ""};
		DATA_BLOB old = data_blob_null, new = data_blob_null;
		NTSTATUS status;

		CHECK(NDR_ERR_CODE_IS_SUCCESS(ndr_push_struct_blob(&old, frame, &cookie,
			(ndr_push_flags_fn_t)ndr_push_vfs_default_durable_cookie)));
		fsp.fsp_flags.delete_on_close = opens[i].delete_on_close;
		disconnect_lease = opens[i].lease;
		disconnect_kept = false;
		status = vfs_default_durable_disconnect(&fsp, old, frame, &new);
		printf("%s: %s\n", opens[i].what, disconnect_kept ? "kept" : "closed");
		CHECK(disconnect_kept == opens[i].kept);
		CHECK(NT_STATUS_EQUAL(status, disconnect_kept ? NT_STATUS_CANCELLED : NT_STATUS_NOT_SUPPORTED));
	}
	TALLOC_FREE(frame);
	printf("PASS disconnect_leases\n");
	return 0;
}

/*
 * A login that names a lost session whose smbd is stuck (patch 0074): from the
 * end of its authentication to its answer, cut from the patched
 * smb2_sesssetup.c (tests/samba/run.py stage), with the idle check from
 * smb2_process.c that runs beside it. The clock is simulated, one second at a
 * time. This stays the last cut: it replaces tevent_add_timer for good.
 */
#include "../auth/gensec/gensec.h"
#include "lib/util/tevent_ntstatus.h"

struct login_timer {
	tevent_timer_handler_t handler;
	void *private_data;
	time_t due;
};
static struct login_timer *login_timer;
static time_t login_clock;
static bool login_no_memory, login_trees_idle;
static struct tevent_req *login_previous;
static NTSTATUS login_previous_status;

static struct {
	struct smbXsrv_session_global session_global;
	struct smbXsrv_session session;
	struct smbXsrv_session_auth auth;
	struct smbXsrv_client client;
	struct smbXsrv_connection xconn;
	struct smbd_server_connection sconn;
	struct smbd_smb2_request smb2req;
	/* What the client saw. */
	time_t last_reply, first_silence, later_silence;
	unsigned pendings, answers;
	NTSTATUS status;
	bool done;
	/* What the idle check did. */
	unsigned shutdowns;
} login;

static int login_timer_gone(struct login_timer *timer)
{
	CHECK(login_timer == timer);
	login_timer = NULL;
	return 0;
}

static struct tevent_timer *login_add_timer(struct tevent_context *ev, TALLOC_CTX *mem_ctx,
	struct timeval due, tevent_timer_handler_t handler, void *private_data)
{
	(void)ev;
	if (login_no_memory) return NULL;
	CHECK(login_timer == NULL);
	login_timer = talloc(mem_ctx, struct login_timer);
	CHECK(login_timer != NULL);
	*login_timer = (struct login_timer){handler, private_data, due.tv_sec};
	talloc_set_destructor(login_timer, login_timer_gone);
	return (struct tevent_timer *)login_timer;
}

static struct timeval login_time_ofs(uint32_t secs, uint32_t usecs)
{
	return (struct timeval){.tv_sec = login_clock + secs, .tv_usec = usecs};
}

static void login_reply(void)
{
	time_t silence = login_clock - login.last_reply;

	if (login.pendings == 0) login.first_silence = silence;
	else login.later_silence = MAX(login.later_silence, silence);
	login.last_reply = login_clock;
}

static void login_send_pending(struct smbd_smb2_request *req)
{
	CHECK(req == &login.smb2req && !login.done);
	login_reply();
	login.pendings++;
}

static NTSTATUS login_gensec_recv(struct tevent_req *req, TALLOC_CTX *mem_ctx, DATA_BLOB *out)
{
	(void)req; (void)mem_ctx; (void)out;
	return NT_STATUS_OK;
}

static NTSTATUS login_session_info(struct gensec_security *gensec, TALLOC_CTX *mem_ctx,
	struct auth_session_info **info)
{
	(void)gensec;
	*info = talloc_zero(mem_ctx, struct auth_session_info);
	CHECK(*info != NULL);
	return NT_STATUS_OK;
}

struct login_request { uint8_t dummy; };

static struct tevent_req *login_previous_send(TALLOC_CTX *mem_ctx, struct tevent_context *ev,
	struct smbXsrv_connection *conn, struct auth_session_info *info, uint64_t previous, uint64_t current)
{
	struct login_request *state = NULL;

	(void)ev;
	CHECK(conn == &login.xconn && info != NULL && previous == 0x1234 && current == 0x5678);
	login_previous = tevent_req_create(mem_ctx, &state, struct login_request);
	CHECK(login_previous != NULL);
	return login_previous;
}

static NTSTATUS login_previous_recv(struct tevent_req *req)
{
	CHECK(req == login_previous);
	return login_previous_status;
}

static NTSTATUS smbd_smb2_auth_generic_return(struct smbXsrv_session *session, struct smbXsrv_session_auth **auth,
	struct smbd_smb2_request *smb2req, uint8_t security_mode, struct auth_session_info *info,
	uint16_t *flags, uint64_t *id)
{
	(void)auth; (void)security_mode; (void)flags; (void)id;
	CHECK(session == &login.session && smb2req == &login.smb2req && info != NULL);
	login.answers++;
	return NT_STATUS_OK;
}

/* A new session's login neither binds a channel nor authenticates again. */
static NTSTATUS login_unexpected(void)
{
	CHECK(!"a new session's login took another's path");
	return NT_STATUS_INTERNAL_ERROR;
}

static NTSTATUS login_messaging_send(struct messaging_context *ctx, struct server_id id, uint32_t type,
	const DATA_BLOB *data)
{
	(void)ctx; (void)data;
	CHECK(type == MSG_SHUTDOWN && id.pid == current_process(ctx).pid);
	login.shutdowns++;
	return NT_STATUS_OK;
}

static bool login_all_idle(struct smbd_server_connection *sconn, time_t now)
{
	(void)sconn; (void)now;
	return login_trees_idle;
}

#undef become_root
#undef unbecome_root
#undef tevent_add_timer
#define become_root() do { } while (0)
#define unbecome_root() do { } while (0)
#define tevent_add_timer login_add_timer
#define timeval_current_ofs login_time_ofs
#define gensec_update_recv login_gensec_recv
#define gensec_session_info login_session_info
#define smb2srv_session_close_previous_send login_previous_send
#define smb2srv_session_close_previous_recv login_previous_recv
#define smbd_smb2_request_send_pending login_send_pending
#define smbd_smb2_bind_auth_return(...) login_unexpected()
#define smbd_smb2_reauth_generic_return(...) login_unexpected()
#define messaging_send login_messaging_send
#define messaging_server_id current_process
#define conn_idle_all login_all_idle
#include "tc_login_wait.inc"
#include "tc_deadtime.inc"
#undef messaging_send
#undef messaging_server_id
#undef conn_idle_all

/* As the real caller does, this frees the request: a use of it, or of its
 * state, after the answer fails under ASan. */
static void login_finished(struct tevent_req *req)
{
	CHECK(!login.done);
	login.status = tevent_req_simple_recv_ntstatus(req);
	login.done = true;
	login_reply();
	login.xconn.smb2.requests = NULL;
	TALLOC_FREE(req);
}

/* The client's last authentication message, one of `requests` compounded ones,
 * is in and was right; it names a previous session unless `previous` is 0. */
static void login_start(TALLOC_CTX *mem_ctx, enum protocol_types protocol, bool apple, unsigned requests,
	uint64_t previous)
{
	struct smbd_smb2_session_setup_state *state = NULL;
	struct login_request *gensec = NULL;
	struct tevent_req *req = NULL, *subreq = NULL;

	ZERO_STRUCT(login);
	login_previous = NULL;
	login_previous_status = NT_STATUS_OK;
	login.last_reply = login_clock;
	login.session_global.session_wire_id = 0x5678;
	login.session_global.apple_client = apple;
	login.session.global = &login.session_global;
	login.client.connections = &login.xconn;
	login.xconn.client = &login.client;
	login.xconn.protocol = protocol;
	login.xconn.transport.status = NT_STATUS_OK;
	login.xconn.smb2.requests = &login.smb2req;
	login.sconn.client = &login.client;
	login.smb2req.sconn = &login.sconn;
	login.smb2req.xconn = &login.xconn;
	login.smb2req.in.vector_count = 1 + requests * SMBD_SMB2_NUM_IOV_PER_REQ;

	req = tevent_req_create(mem_ctx, &state, struct smbd_smb2_session_setup_state);
	CHECK(req != NULL);
	tevent_req_set_callback(req, login_finished, NULL);
	state->smb2req = &login.smb2req;
	state->session = &login.session;
	state->auth = &login.auth;
	state->in_previous_session_id = previous;
	subreq = tevent_req_create(state, &gensec, struct login_request);
	CHECK(subreq != NULL);
	tevent_req_set_callback(subreq, smbd_smb2_session_setup_gensec_done, req);
	tevent_req_done(subreq);
}

/* Whether smbd keeps the connection at its regular check. */
static bool login_idle_check(void)
{
	struct timeval now = login_time_ofs(0, 0);
	unsigned before = login.shutdowns;
	bool kept = deadtime_fn(&now, &login.sconn);

	CHECK(login.shutdowns == before + (kept ? 0 : 1));
	return kept;
}

static void login_second(void)
{
	struct login_timer *timer = login_timer;

	login_clock++;
	if (timer != NULL && timer->due <= login_clock) {
		timer->handler(NULL, (struct tevent_timer *)timer, login_time_ofs(0, 0), timer->private_data);
	}
}

static void login_seconds(unsigned seconds)
{
	while (seconds-- > 0) login_second();
}

/* The same with smbd's check, every IDLE_CLOSED_TIMEOUT seconds. */
static bool login_second_checked(void)
{
	login_second();
	return login_clock % IDLE_CLOSED_TIMEOUT != 0 || login_idle_check();
}

/*
 * No old smbd ever lets go here. How long each client waits for an answer, in
 * seconds: for the first one, for the next after a STATUS_PENDING, and in all.
 * smbd cannot tell Windows from Linux, so the one that gives up first `decides`
 * how long both wait: as long as it can, to a tick.
 */
static void login_waits(TALLOC_CTX *mem_ctx)
{
	static const struct {
		const char *name;
		enum protocol_types protocol;
		bool apple;
		unsigned requests;
		time_t first, later, all;
		bool decides;
	} clients[] = {
		{"macOS 11.3 and later", PROTOCOL_SMB3_11, true, 1, 120, 120, 600, true},
		{"macOS before that", PROTOCOL_SMB3_02, true, 1, 120, 0, 120, true},
		{"Windows 10 and later", PROTOCOL_SMB3_11, false, 1, 60, 240, 240, false},
		{"Linux", PROTOCOL_SMB3_11, false, 1, 180, 180, 180, true},
		{"Windows 8.1", PROTOCOL_SMB3_02, false, 1, 60, 0, 60, true},
		{"Windows 7", PROTOCOL_SMB2_10, false, 1, 60, 0, 60, true},
		/* Only the last request of a compound may get STATUS_PENDING. */
		{"a Mac's compound", PROTOCOL_SMB3_11, true, 2, 120, 0, 120, true},
		{"another client's compound", PROTOCOL_SMB3_11, false, 2, 60, 0, 60, true},
	};
	size_t i;
	time_t phase, began, took;

	for (i = 0; i < ARRAY_SIZE(clients); i++) {
		/* smbd's check can fall anywhere in the wait. */
		for (phase = 0; phase < IDLE_CLOSED_TIMEOUT; phase++) {
			login_clock = began = phase;
			login_start(mem_ctx, clients[i].protocol, clients[i].apple, clients[i].requests, 0x1234);
			while (!login.done && login_clock - began <= clients[i].all) {
				CHECK(login_second_checked());
			}
			took = login_clock - began;
			if (phase == 0) {
				printf("%s: %u STATUS_PENDING, answered after %u s\n",
				       clients[i].name, login.pendings, (unsigned)took);
			}
			CHECK(login.done && NT_STATUS_IS_OK(login.status) && login.answers == 1);
			CHECK(login.first_silence <= clients[i].first);
			CHECK(login.later_silence <= clients[i].later);
			CHECK(took <= clients[i].all);
			CHECK(!clients[i].decides || took + TC_PREVIOUS_TICK_SECONDS > clients[i].all);
			/* Old macOS miscounts its credits after one. */
			CHECK((login.pendings != 0) ==
			      (clients[i].protocol >= PROTOCOL_SMB3_11 && clients[i].requests == 1));
			CHECK(login_timer == NULL);
			/* A client that connects no share is then closed, but has
			 * had a minute to do it. */
			began = login_clock;
			while (login_second_checked()) {
				CHECK(login_clock - began < 2 * IDLE_CLOSED_TIMEOUT);
			}
			CHECK(login_clock - began >= IDLE_CLOSED_TIMEOUT);
		}
	}
}

/* The old session closes, before the first tick or between two. */
static void login_released(TALLOC_CTX *mem_ctx)
{
	unsigned after;

	for (after = 10; after <= 130; after += 60) {
		login_start(mem_ctx, PROTOCOL_SMB3_11, true, 1, 0x1234);
		login_seconds(after);
		CHECK(!login.done && login.pendings == after / TC_PREVIOUS_TICK_SECONDS);
		tevent_req_done(login_previous);
		CHECK(login.done && NT_STATUS_IS_OK(login.status) && login.answers == 1);
		CHECK(login_timer == NULL);

		/* It could not be closed: the login fails with it. */
		login_start(mem_ctx, PROTOCOL_SMB3_11, true, 1, 0x1234);
		login_seconds(after);
		login_previous_status = NT_STATUS_NO_MEMORY;
		tevent_req_done(login_previous);
		CHECK(login.done && NT_STATUS_EQUAL(login.status, NT_STATUS_NO_MEMORY) && login.answers == 0);
		CHECK(login_timer == NULL);
	}
	/* A first login, or one that names its own session, waits for nothing. */
	for (after = 0; after < 2; after++) {
		login_start(mem_ctx, PROTOCOL_SMB3_11, true, 1, after ? 0x5678 : 0);
		CHECK(login.done && NT_STATUS_IS_OK(login.status) && login.answers == 1);
		CHECK(login_previous == NULL && login_timer == NULL && login.pendings == 0);
	}
}

/*
 * The client hangs up: its smbd must not stay for the rest of the wait. The end
 * of the connection marks the new session deleted, but it is freed only after
 * this request, so a login answered now would bring it back.
 */
static void login_client_gone(TALLOC_CTX *mem_ctx)
{
	unsigned apple, closes;

	for (apple = 0; apple < 2; apple++) {
		for (closes = 0; closes < 2; closes++) {
			login_start(mem_ctx, PROTOCOL_SMB3_11, apple != 0, 1, 0x1234);
			login_seconds(TC_PREVIOUS_TICK_SECONDS + 1);
			CHECK(!login.done && login.pendings == 1 && login_idle_check());
			login.xconn.transport.status = NT_STATUS_CONNECTION_RESET;
			login.session.status = NT_STATUS_USER_SESSION_DELETED;
			CHECK(!login_idle_check());
			if (closes) {
				/* The old session closes before the next tick. */
				tevent_req_done(login_previous);
			} else {
				login_seconds(TC_PREVIOUS_TICK_SECONDS);
			}
			CHECK(login.done && NT_STATUS_EQUAL(login.status, NT_STATUS_USER_SESSION_DELETED));
			CHECK(login.pendings == 1 && login.answers == 0 && login_timer == NULL);
			CHECK(!login.sconn.login_answered);
		}
	}
}

/* Without its timer a wait has no end, so the login fails instead. */
static void login_without_timer(TALLOC_CTX *mem_ctx)
{
	unsigned ticks;

	for (ticks = 0; ticks < 2; ticks++) {
		login_no_memory = ticks == 0;
		login_start(mem_ctx, PROTOCOL_SMB3_11, true, 1, 0x1234);
		login_no_memory = true;
		login_seconds(ticks * TC_PREVIOUS_TICK_SECONDS);
		login_no_memory = false;
		CHECK(login.done && NT_STATUS_EQUAL(login.status, NT_STATUS_NO_MEMORY));
		CHECK(login.answers == 0 && login_timer == NULL);
	}
}

/* Apart from such a login, smbd's check decides as upstream's. */
static void login_idle(TALLOC_CTX *mem_ctx)
{
	(void)mem_ctx;
	/* No share and nothing asked: closed, also before SMB2 starts. */
	ZERO_STRUCT(login);
	CHECK(!login_idle_check());
	login.sconn.client = &login.client;
	CHECK(!login_idle_check());
	login.client.connections = &login.xconn;
	CHECK(!login_idle_check());
	/* With a share, only its use counts. */
	login.sconn.num_connections = 1;
	CHECK(login_idle_check());
	login_trees_idle = true;
	login.xconn.smb2.requests = &login.smb2req;
	login.sconn.login_answered = true;
	CHECK(!login_idle_check());
}

static int login_case(const char *name)
{
	TALLOC_CTX *frame = talloc_stackframe();

	setup_logging(name, DEBUG_STDERR);
	/* The wait logs each tick; login_waits has thousands. */
	debuglevel_set(-1);
	if (!strcmp(name, "login_waits")) login_waits(frame);
	else if (!strcmp(name, "login_released")) login_released(frame);
	else if (!strcmp(name, "login_client_gone")) login_client_gone(frame);
	else if (!strcmp(name, "login_without_timer")) login_without_timer(frame);
	else {
		CHECK(!strcmp(name, "login_idle"));
		login_idle(frame);
	}
	TALLOC_FREE(frame);
	printf("PASS %s\n", name);
	return 0;
}

int main(int argc, char **argv)
{
	TALLOC_CTX *frame = talloc_stackframe();
	struct smbXsrv_open_table *table = talloc_zero(frame, struct smbXsrv_open_table);
	struct smbXsrv_client_global client_global = {0};
	struct smbXsrv_client client = {.global = &client_global, .open_table = table};
	struct smbXsrv_connection conn = {.client = &client};
	struct smbXsrv_session_global session_global = {0};
	struct smbXsrv_session session = {.global = &session_global};
	struct smbXsrv_tcon_global tcon_global = {0};
	struct smbXsrv_tcon tcon = {.global = &tcon_global};
	struct auth_session_info auth = {0};
	struct security_token token = {0};
	struct dom_sid owner = global_sid_System;
	struct GUID create_guid = {.time_low = 22};
	struct smb2_lease_key lease_key = {0};
	struct smbXsrv_open *opened = NULL;
	struct smbXsrv_open_global_key_buf key_buf;
	NTSTATUS status, expected = NT_STATUS_OK;
	unsigned id, expected_attempts = 1;
	const struct GUID *guid = NULL;
	CHECK(argc == 2 && frame && table);
	if (!strncmp(argv[1], "rename_", 7)) return rename_descendants(argv[1]);
	if (!strncmp(argv[1], "scavenger_hello_", 16)) {
		return scavenger_hello(argv[1]);
	}
	if (!strncmp(argv[1], "rescan_", 7) || !strncmp(argv[1], "cleanup_", 8)) {
		return rescan_case(argv[1]);
	}
	if (!strncmp(argv[1], "brlock_", 7)) return brlock_reconnect(argv[1]);
	if (!strncmp(argv[1], "login_", 6)) return login_case(argv[1]);
	if (!strcmp(argv[1], "disconnect_leases")) return disconnect_leases();
	/* A v1 reconnect names no create GUID. */
	if (strncmp(argv[1], "v1_", 3)) guid = &create_guid;
	setup_logging(argv[0], DEBUG_STDERR);
	alarm(10);
	table->local.idr = idr_init(table);
	table->local.lowest_id = 1;
	table->local.highest_id = 100;
	table->local.max_opens = 100;
	database = db_open_rbt(table);
	CHECK(database && table->local.idr);
	table->global.db_ctx = database;
	record_key = smbXsrv_open_global_id_to_key(7, &key_buf);
	client_global.client_guid.time_low = 11;
	token.num_sids = 1;
	token.sids = &owner;
	auth.security_token = &token;
	session_global.auth_session_info = &auth;
	session_global.session_global_id = 31;
	tcon_global.tcon_global_id = 41;
	record = (struct smbXsrv_open_global) {
		.open_global_id = 7, .open_persistent_id = 7, .durable = true,
		.server_id = {.pid = 123}, .client_guid = client_global.client_guid,
		.create_guid = create_guid, .open_owner = owner,
	};
	/* A live open is only "still busy": FILE_NOT_AVAILABLE, never taken over.
	 * The create defers and asks again; the client never sees this status. */
	if (!strcmp(argv[1], "live")) expected = NT_STATUS_FILE_NOT_AVAILABLE;
	/* One this smbd itself holds cannot be released by waiting: refused at
	 * once, as upstream does. */
	else if (!strcmp(argv[1], "live_self")) {
		self_live = true;
		record.server_id.pid = 456;
		expected = NT_STATUS_OBJECT_NAME_NOT_FOUND;
	}
	else if (!strcmp(argv[1], "already_disconnected") || !strcmp(argv[1], "v1_reconnect"))
		server_id_set_disconnected(&record.server_id);
	else if (!strcmp(argv[1], "client_mismatch")) { record.client_guid.time_low++; expected = NT_STATUS_OBJECT_NAME_NOT_FOUND; }
	else if (!strcmp(argv[1], "create_mismatch")) { record.create_guid.time_low++; expected = NT_STATUS_OBJECT_NAME_NOT_FOUND; }
	else if (!strcmp(argv[1], "owner_mismatch")) { record.open_owner = global_sid_Anonymous; expected = NT_STATUS_ACCESS_DENIED; }
	else if (!strcmp(argv[1], "not_durable")) { record.durable = false; expected = NT_STATUS_OBJECT_NAME_NOT_FOUND; }
	else if (!strcmp(argv[1], "database_failure")) { fail_db = true; expected = NT_STATUS_INTERNAL_DB_CORRUPTION; }
	write_record();
	if (!strcmp(argv[1], "transition") || !strcmp(argv[1], "v1_transition")) {
		/* Busy while the old smbd holds the open; the next try, after the
		 * old smbd marked it disconnected, takes it over. */
		status = smb2srv_open_recreate(&conn, &session, &tcon, 7, guid, &lease_key, 0, &opened);
		CHECK(NT_STATUS_EQUAL(status, NT_STATUS_FILE_NOT_AVAILABLE) && opened == NULL);
		CHECK(table->local.num_opens == 0);
		server_id_set_disconnected(&record.server_id);
		write_record();
		expected_attempts = 2;
	}
	status = smb2srv_open_recreate(&conn, &session, &tcon, 7, guid, &lease_key, 0, &opened);
	CHECK(NT_STATUS_EQUAL(status, expected));
	CHECK(lock_depth == 0);
	CHECK(attempts == expected_attempts);
	if (!strcmp(argv[1], "live") || !strcmp(argv[1], "live_self")) {
		/* The holder still owns the stored record. */
		TDB_DATA stored;
		struct smbXsrv_open_global *decoded = NULL;
		CHECK(NT_STATUS_IS_OK(dbwrap_fetch(database, frame, record_key, &stored)));
		CHECK(NT_STATUS_IS_OK(smbXsrv_open_global_parse_record(frame, record_key, stored, &decoded)));
		CHECK(decoded->server_id.pid == record.server_id.pid);
	}
	if (NT_STATUS_IS_OK(status)) {
		TDB_DATA stored;
		struct smbXsrv_open_global *decoded = NULL;
		CHECK(opened && table->local.num_opens == 1);
		CHECK(opened->session == &session && opened->tcon == &tcon);
		CHECK(opened->global->server_id.pid == 456);
		CHECK(NT_STATUS_IS_OK(dbwrap_fetch(database, frame, record_key, &stored)));
		CHECK(NT_STATUS_IS_OK(smbXsrv_open_global_parse_record(frame, record_key, stored, &decoded)));
		CHECK(decoded->server_id.pid == 456 && decoded->open_volatile_id == opened->local_id);
		/* No live smbd session exists in this fixture to run the unrelated
		 * full server-close destructor during test teardown. */
		talloc_set_destructor(opened, NULL);
	} else {
		CHECK(opened == NULL && table->local.num_opens == 0);
		/* An unsuccessful attempt must free its local slot. */
		for (id = table->local.lowest_id; id <= table->local.highest_id; id++) {
			CHECK(idr_find(table->local.idr, id) == NULL);
		}
	}
	TALLOC_FREE(frame);
	printf("PASS %s\n", argv[1]);
	return 0;
}
