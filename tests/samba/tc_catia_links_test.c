/* Execute the real vfs_catia against a recording NEXT module: its link hooks (Samba patches
 * 0058 and 0059), its mapping of names that end in a dot or a space (0086 and 0087), and
 * what happens to such names, and to those they hide, as clients change them (0088).
 * macOS sends ':' '*' '?' ... as private-use code points that vfs_fruit tells catia to map
 * back to the real characters on disk; symlink reads, creates and the xattr calls a
 * descriptor-less link makes by path must all see the name on disk. Link targets are mapped
 * the same way, through catia's translate_name: the production tc_native_links_map_target()
 * and the real FSCTL_GET_REPARSE_POINT symlink path of util_reparse.c. Kept apart from
 * tc_native_links_test: including vfs_catia.c links most of the VFS layer into the binary. */
#include "includes.h"
#include "system/filesys.h"
#include "smbd/smbd.h"
#include "smbd/globals.h"

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%s:%d: %s errno=%d\n", __FILE__, __LINE__, #x, errno); exit(90); } } while (0)

/* vfs_catia maps the private-use characters macOS sends back to the real ones on disk, with
 * the mapping vfs_fruit configures for "fruit:encoding = native". */
#include "string_replace.h"
static const char *test_catia_maps[] = { macos_string_replace_map, NULL };
#define UNMAPPED_SNUM 2 /* a share that stores a Mac's characters as they are */
#define lp_parm_string_list(snum, type, option, def) \
	((snum) != -1 && (snum) != UNMAPPED_SNUM && strcmp((type), "catia") == 0 && \
	 strcmp((option), "mappings") == 0 ? test_catia_maps : (def))
/* Only Apple's kernels have getattrlist(2): the small disk below answers it. */
static int test_getattrlist(const char *path, const void *list, void *reply, size_t size);
#define TC_GETATTRLIST test_getattrlist
#define vfs_catia_init regression_catia_init
#include "vfs_catia.c"
#undef lp_parm_string_list

/* util_reparse.c reads a link's target; smbd_base links the production copy, so this one
 * runs under distinct names with the link and its directory supplied here. */
static bool links_enabled = true;
static const char *native_target;
static NTSTATUS test_parent_pathref(TALLOC_CTX *ctx, struct files_struct *dirfsp,
	const struct smb_filename *name, struct smb_filename **parent, struct smb_filename **atname);
static NTSTATUS test_read_symlink_reparse(TALLOC_CTX *ctx, struct files_struct *dirfsp,
	struct smb_filename *name, struct reparse_data_buffer **reparse);
#define fsctl_get_reparse_point t_fsctl_get_reparse_point
#define fsctl_get_reparse_tag t_fsctl_get_reparse_tag
#define fsctl_set_reparse_point t_fsctl_set_reparse_point
#define fsctl_del_reparse_point t_fsctl_del_reparse_point
#define fdos_mode(fsp) ((void)(fsp), FILE_ATTRIBUTE_REPARSE_POINT)
#define parent_pathref test_parent_pathref
#define read_symlink_reparse test_read_symlink_reparse
#define tc_native_links_enabled(conn) ((void)(conn), links_enabled)
#include "util_reparse.c"
#undef tc_native_links_enabled
#undef read_symlink_reparse
#undef parent_pathref
#undef fdos_mode

static char next_seen[256];

static int next_readlinkat(vfs_handle_struct *h, const struct files_struct *dirfsp,
	const struct smb_filename *name, char *buf, size_t bufsiz)
{
	(void)h; (void)dirfsp;
	strlcpy(next_seen, name->base_name, sizeof(next_seen));
	CHECK(bufsiz > 0);
	buf[0] = 't';
	return 1;
}

static int next_symlinkat(vfs_handle_struct *h, const struct smb_filename *target,
	struct files_struct *dirfsp, const struct smb_filename *name)
{
	(void)h; (void)dirfsp;
	CHECK(strcmp(target->base_name, "t") == 0);
	strlcpy(next_seen, name->base_name, sizeof(next_seen));
	return 0;
}

/* What an fd-less link's xattr backend sees: the file name it will reach by path. */
static void seen_xattr(struct files_struct *fsp, const char *name)
{
	snprintf(next_seen, sizeof(next_seen), "%s|%s", fsp->fsp_name->base_name, name);
}

static ssize_t next_fgetxattr(vfs_handle_struct *h, struct files_struct *fsp, const char *name,
	void *value, size_t size)
{
	(void)h; (void)value; (void)size;
	seen_xattr(fsp, name);
	return 0;
}

static int next_fsetxattr(vfs_handle_struct *h, struct files_struct *fsp, const char *name,
	const void *value, size_t size, int flags)
{
	(void)h; (void)value; (void)size; (void)flags;
	seen_xattr(fsp, name);
	return 0;
}

static int next_fremovexattr(vfs_handle_struct *h, struct files_struct *fsp, const char *name)
{
	(void)h;
	seen_xattr(fsp, name);
	return 0;
}

/* vfs_default: nothing to map below catia. */
static NTSTATUS next_translate_name(vfs_handle_struct *h, const char *name,
	enum vfs_translate_direction direction, TALLOC_CTX *ctx, char **mapped)
{
	(void)h; (void)name; (void)direction; (void)ctx; (void)mapped;
	return NT_STATUS_NONE_MAPPED;
}

static NTSTATUS test_parent_pathref(TALLOC_CTX *ctx, struct files_struct *dirfsp,
	const struct smb_filename *name, struct smb_filename **parent, struct smb_filename **atname)
{
	(void)dirfsp;
	*parent = synthetic_smb_fname(ctx, ".", NULL, NULL, 0, 0);
	CHECK(*parent != NULL);
	*atname = synthetic_smb_fname(*parent, name->base_name, NULL, NULL, 0, 0);
	CHECK(*atname != NULL);
	return NT_STATUS_OK;
}

/* files.c: the link's own bytes, a relative target. */
static NTSTATUS test_read_symlink_reparse(TALLOC_CTX *ctx, struct files_struct *dirfsp,
	struct smb_filename *name, struct reparse_data_buffer **reparse)
{
	(void)dirfsp; (void)name;
	*reparse = talloc_zero(ctx, struct reparse_data_buffer);
	CHECK(*reparse != NULL);
	(*reparse)->tag = IO_REPARSE_TAG_SYMLINK;
	(*reparse)->parsed.lnk.substitute_name = talloc_strdup(*reparse, native_target);
	(*reparse)->parsed.lnk.flags = SYMLINK_FLAG_RELATIVE;
	CHECK((*reparse)->parsed.lnk.substitute_name != NULL);
	return NT_STATUS_OK;
}

/* The target a client reads for "lnk" through FSCTL_GET_REPARSE_POINT. */
static const char *client_target(TALLOC_CTX *ctx, struct files_struct *lnk, const char *native)
{
	struct reparse_data_buffer *buf = talloc_zero(ctx, struct reparse_data_buffer);
	uint8_t *data = NULL;
	uint32_t tag = 0, len = 0;
	CHECK(buf != NULL);
	native_target = native;
	CHECK(NT_STATUS_IS_OK(t_fsctl_get_reparse_point(lnk, ctx, &tag, &data, UINT16_MAX, &len)));
	CHECK(tag == IO_REPARSE_TAG_SYMLINK);
	CHECK(NT_STATUS_IS_OK(reparse_data_buffer_parse(buf, buf, data, len)));
	return buf->parsed.lnk.substitute_name;
}

/* A disk for the dot_space_names case: the names that exist, below dirfsp. */
static const char *const *disk;
static const char *denied;
static int lookups;

static int next_fstatat(vfs_handle_struct *h, const struct files_struct *dirfsp,
	const struct smb_filename *name, SMB_STRUCT_STAT *st, int flags)
{
	int i;
	(void)h;
	CHECK(dirfsp != NULL && flags == AT_SYMLINK_NOFOLLOW && name->stream_name == NULL);
	*st = (SMB_STRUCT_STAT){ .st_ex_mode = S_IFREG | 0644 };
	lookups++;
	if (denied != NULL && strcmp(name->base_name, denied) == 0) {
		errno = EACCES;
		return -1;
	}
	for (i = 0; disk != NULL && disk[i] != NULL; i++) {
		if (strcmp(name->base_name, disk[i]) == 0) {
			return 0;
		}
	}
	errno = ENOENT;
	return -1;
}

static int seen_name(const struct smb_filename *name)
{
	strlcpy(next_seen, name->base_name, sizeof(next_seen));
	return 0;
}

static int next_openat(vfs_handle_struct *h, const struct files_struct *dirfsp,
	const struct smb_filename *name, struct files_struct *fsp, const struct vfs_open_how *how)
{
	(void)h; (void)how;
	if (name->stream_name != NULL) {
		/* A stream belongs to its base handle; there is no directory to look in. */
		CHECK(dirfsp == NULL && fsp->base_fsp != NULL);
		strlcpy(next_seen, fsp->base_fsp->fsp_name->base_name, sizeof(next_seen));
		return 0;
	}
	/* The new handle's own path is mapped by the same rule as the name opened. */
	CHECK(strncmp(fsp->fsp_name->base_name, "d/", 2) == 0);
	CHECK(strcmp(fsp->fsp_name->base_name + 2, name->base_name) == 0);
	return seen_name(name);
}

static int next_renameat(vfs_handle_struct *h, struct files_struct *srcfsp, const struct smb_filename *src,
	struct files_struct *dstfsp, const struct smb_filename *dst, const struct vfs_rename_how *how)
{
	(void)h; (void)srcfsp; (void)dstfsp; (void)how;
	snprintf(next_seen, sizeof(next_seen), "%s|%s", src->base_name, dst->base_name);
	return 0;
}

static int next_mkdirat(vfs_handle_struct *h, struct files_struct *dirfsp, const struct smb_filename *name,
	mode_t mode)
{
	(void)h; (void)dirfsp; (void)mode;
	return seen_name(name);
}

static int next_unlinkat(vfs_handle_struct *h, struct files_struct *dirfsp, const struct smb_filename *name,
	int flags)
{
	(void)h; (void)dirfsp; (void)flags;
	return seen_name(name);
}

static int next_stat(vfs_handle_struct *h, struct smb_filename *name) { (void)h; return seen_name(name); }
static int next_chdir(vfs_handle_struct *h, const struct smb_filename *name) { (void)h; return seen_name(name); }

static int next_lchown(vfs_handle_struct *h, const struct smb_filename *name, uid_t uid, gid_t gid)
{
	(void)h; (void)uid; (void)gid;
	return seen_name(name);
}

static struct smb_filename *next_realpath(vfs_handle_struct *h, TALLOC_CTX *ctx, const struct smb_filename *name)
{
	(void)h;
	seen_name(name);
	return synthetic_smb_fname(ctx, "/real", NULL, NULL, 0, 0);
}

static int next_fchmod(vfs_handle_struct *h, struct files_struct *fsp, mode_t mode)
{
	(void)h; (void)mode;
	return seen_name(fsp->fsp_name);
}

static struct vfs_fn_pointers next_fns = {
	.fstatat_fn = next_fstatat,
	.openat_fn = next_openat,
	.renameat_fn = next_renameat,
	.mkdirat_fn = next_mkdirat,
	.unlinkat_fn = next_unlinkat,
	.stat_fn = next_stat,
	.lstat_fn = next_stat,
	.chdir_fn = next_chdir,
	.lchown_fn = next_lchown,
	.realpath_fn = next_realpath,
	.fchmod_fn = next_fchmod,
	.readlinkat_fn = next_readlinkat,
	.symlinkat_fn = next_symlinkat,
	.fgetxattr_fn = next_fgetxattr,
	.fsetxattr_fn = next_fsetxattr,
	.fremovexattr_fn = next_fremovexattr,
	.translate_name_fn = next_translate_name,
};

static struct files_struct *test_fsp(TALLOC_CTX *ctx, connection_struct *conn, const char *name,
	mode_t mode)
{
	struct files_struct *fsp = talloc_zero(ctx, struct files_struct);
	CHECK(fsp != NULL);
	fsp->conn = conn;
	fsp->fsp_name = synthetic_smb_fname(fsp, name, NULL, NULL, 0, 0);
	CHECK(fsp->fsp_name != NULL);
	fsp->fsp_name->st.st_ex_mode = mode;
	fsp->fh = fd_handle_create(fsp);
	CHECK(fsp->fh != NULL);
	fsp_set_fd(fsp, -1);
	return fsp;
}

/* U+F028 and U+F029: the last space and the last dot of a name, as macOS sends them. */
#define SPC "\xef\x80\xa8"
#define DOT "\xef\x80\xa9"
#define COLON "\xef\x80\xa2"

static void dot_space_names(TALLOC_CTX *ctx, connection_struct *conn, struct vfs_handle_struct *cat,
	struct files_struct *dir)
{
	static const struct {
		const char *sent;
		const char *disk[4];
		const char *want;
		int lookups;
	} names[] = {
		/* Any other name costs no lookup. */
		{ "plain. txt", { NULL }, "plain. txt", 0 },
		{ "x" COLON "y", { NULL }, "x:y", 0 },
		{ "in" DOT "side", { "in.side" }, "in" DOT "side", 0 },
		/* A new name gets the real character. */
		{ "New" DOT, { NULL }, "New.", 1 },
		{ "New" SPC, { NULL }, "New ", 1 },
		/* Stored with the real character, as AFP does. */
		{ "Afp" DOT, { "Afp." }, "Afp.", 1 },
		{ "Afp" SPC, { "Afp " }, "Afp ", 1 },
		/* Stored with the code point, as Samba did. */
		{ "Old" DOT, { "Old" DOT }, "Old" DOT, 1 },
		{ "Old" SPC, { "Old" SPC }, "Old" SPC, 1 },
		{ "x" COLON "y" DOT, { "x:y" DOT }, "x:y" DOT, 1 },
		/* The other character's name is another name. */
		{ "Old" DOT, { "Old" SPC }, "Old.", 1 },
		/* With both, the code point's opens, as it did before Samba mapped the character. */
		{ "Both" DOT, { "Both." , "Both" DOT }, "Both" DOT, 1 },
		/* Every component is looked up below the ones already found. If one is missing below a name
		 * stored with the code point, that name is looked up again: a save can have renamed it. */
		{ "A" DOT "/B" SPC "/mid/c" DOT, { "A" DOT, "A" DOT "/B ", "A" DOT "/B /mid/c" DOT },
		  "A" DOT "/B /mid/c" DOT, 4 },
		{ "A" DOT "/new" DOT, { "A" DOT, "new" DOT }, "A" DOT "/new.", 3 },
		{ "No" DOT "/x" DOT, { NULL }, "No./x.", 2 },
		{ "/abs" DOT "/x", { "/abs" DOT }, "/abs" DOT "/x", 1 },
		/* A name is never mapped to "." or "..": those would leave the directory. */
		{ DOT, { NULL }, DOT, 0 },
		{ "." DOT, { NULL }, "." DOT, 0 },
		{ "sub/." DOT "/." DOT "/x", { NULL }, "sub/." DOT "/." DOT "/x", 0 },
		{ ".." DOT, { NULL }, "...", 1 },
		{ "." SPC, { NULL }, ". ", 1 },
	};
	static const char *const old[] = { "Old" DOT, NULL };
	static const char *const old_path[] = { "d/Old" DOT, NULL };
	struct smb_filename *sent = synthetic_smb_fname(ctx, "Old" DOT, NULL, NULL, 0, 0);
	struct smb_filename *path = synthetic_smb_fname(ctx, "d/Old" DOT, NULL, NULL, 0, 0);
	struct smb_filename *fresh = synthetic_smb_fname(ctx, "New" DOT, NULL, NULL, 0, 0);
	struct smb_filename target = { .base_name = discard_const_p(char, "t") };
	struct smb_filename *real = NULL;
	struct vfs_open_how how = { .flags = O_RDONLY };
	struct vfs_rename_how rename_how = { .flags = 0 };
	struct smb_filename *stream = NULL;
	struct files_struct *fsp = NULL, *base = NULL;
	char buf[8];
	size_t i;

	CHECK(sent != NULL && path != NULL && fresh != NULL);
	for (i = 0; i < ARRAY_SIZE(names); i++) {
		struct smb_filename *name = synthetic_smb_fname(ctx, names[i].sent, NULL, NULL, 0, 0);
		CHECK(name != NULL);
		disk = names[i].disk;
		lookups = 0;
		CHECK(catia_readlinkat(cat, dir, name, buf, sizeof(buf)) == 1);
		if (strcmp(next_seen, names[i].want) != 0 || lookups != names[i].lookups) {
			fprintf(stderr, "names[%zu]: \"%s\" gave \"%s\" after %d lookups, want \"%s\" after %d\n",
				i, names[i].sent, next_seen, lookups, names[i].want, names[i].lookups);
			exit(90);
		}
		/* The caller keeps the client's name. */
		CHECK(strcmp(name->base_name, names[i].sent) == 0);
		TALLOC_FREE(name);
	}

	/* A name that cannot be looked up is not one that is there: the call gets the real character. */
	disk = old;
	denied = "Old" DOT;
	lookups = 0;
	CHECK(catia_unlinkat(cat, dir, sent, 0) == 0 && strcmp(next_seen, "Old.") == 0 && lookups == 1);
	denied = NULL;

	/* Every call that takes a name below a directory. */
	CHECK(catia_unlinkat(cat, dir, sent, 0) == 0 && strcmp(next_seen, "Old" DOT) == 0);
	CHECK(catia_mkdirat(cat, dir, sent, 0755) == 0 && strcmp(next_seen, "Old" DOT) == 0);
	CHECK(catia_renameat(cat, dir, sent, dir, fresh, &rename_how) == 0);
	CHECK(strcmp(next_seen, "Old" DOT "|New.") == 0);
	CHECK(catia_renameat(cat, dir, fresh, dir, sent, &rename_how) == 0);
	CHECK(strcmp(next_seen, "New.|Old" DOT) == 0);
	CHECK(catia_readlinkat(cat, dir, sent, buf, sizeof(buf)) == 1 && strcmp(next_seen, "Old" DOT) == 0);
	CHECK(catia_symlinkat(cat, &target, dir, sent) == 0 && strcmp(next_seen, "Old" DOT) == 0);

	/* Every call that takes a path from the share's root. */
	disk = old_path;
	CHECK(catia_stat(cat, path) == 0 && strcmp(next_seen, "d/Old" DOT) == 0);
	CHECK(catia_lstat(cat, path) == 0 && strcmp(next_seen, "d/Old" DOT) == 0);
	CHECK(catia_lchown(cat, path, 0, 0) == 0 && strcmp(next_seen, "d/Old" DOT) == 0);
	CHECK(catia_chdir(cat, path) == 0 && strcmp(next_seen, "d/Old" DOT) == 0);
	real = catia_realpath(cat, ctx, path);
	CHECK(real != NULL && strcmp(next_seen, "d/Old" DOT) == 0);
	CHECK(strcmp(path->base_name, "d/Old" DOT) == 0);

	/* A handle's own path, which calls without a descriptor use: later calls only check that
	 * the name found is still there (0088), and nothing at all for any other name. */
	fsp = test_fsp(conn, conn, "d/Old" DOT, S_IFREG | 0644);
	lookups = 0;
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "d/Old" DOT) == 0 && lookups == 1);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "d/Old" DOT) == 0 && lookups == 2);
	CHECK(strcmp(fsp->fsp_name->base_name, "d/Old" DOT) == 0);
	TALLOC_FREE(fsp);
	fsp = test_fsp(conn, conn, "d/New" DOT, S_IFREG | 0644);
	lookups = 0;
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "d/New.") == 0 && lookups == 1);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "d/New.") == 0 && lookups == 1);
	TALLOC_FREE(fsp);

	/* An open finds the same spelling for the name and for the new handle's path. */
	{
		static const char *const both[] = { "Old" DOT, "d/Old" DOT, NULL };
		disk = both;
		fsp = test_fsp(conn, conn, "d/Old" DOT, 0);
		CHECK(catia_openat(cat, dir, sent, fsp, &how) == 0 && strcmp(next_seen, "Old" DOT) == 0);
		TALLOC_FREE(fsp);
		fsp = test_fsp(conn, conn, "d/New" DOT, 0);
		CHECK(catia_openat(cat, dir, fresh, fsp, &how) == 0 && strcmp(next_seen, "New.") == 0);
		TALLOC_FREE(fsp);
		/* smbd opens a named stream (a Mac's xattr) without a directory: the base handle's
		 * path is the one looked up. */
		base = test_fsp(conn, conn, "d/Old" DOT, S_IFDIR | 0755);
		fsp = test_fsp(conn, conn, "d/Old" DOT, 0);
		stream = synthetic_smb_fname(ctx, "Old" DOT, ":com.apple.provenance", NULL, 0, 0);
		CHECK(stream != NULL);
		fsp->base_fsp = base;
		CHECK(catia_openat(cat, NULL, stream, fsp, &how) == 0 && strcmp(next_seen, "d/Old" DOT) == 0);
		CHECK(strcmp(base->fsp_name->base_name, "d/Old" DOT) == 0);
		fsp->base_fsp = NULL;
		TALLOC_FREE(stream);
		TALLOC_FREE(fsp);
		TALLOC_FREE(base);
	}
	disk = NULL;
	TALLOC_FREE(real);
	TALLOC_FREE(fresh);
	TALLOC_FREE(path);
	TALLOC_FREE(sent);
}

/* A small disk for the rename_on_save cases, below the share root. A node is a path; its
 * inode number tells the objects apart after renames. Like HFS, it finds a name whatever its
 * case and keeps the case it was stored with. */
enum kind { FILE_NODE = false, DIR_NODE = true, LINK_NODE };
struct node { const char *path; int ino; int kind; };
#define NODES 12
static struct { char path[128]; int ino; int kind; } tree[NODES];
static const char *no_rename; /* renaming this path fails */
static const char *no_lookup; /* looking up this path fails */
static const char *no_unlink; /* removing this path fails */
static int hard_linked; /* this inode has another name, elsewhere */
static int renames;
static char logged[1024]; /* what smbd logged at level 0 */

static void test_log(void *private_data, int level, const char *msg)
{
	(void)private_data;
	if (level == 0) {
		strlcat(logged, msg, sizeof(logged));
	}
}

static void tree_set(const struct node *nodes)
{
	int i;
	ZERO_STRUCT(tree);
	for (i = 0; nodes[i].path != NULL; i++) {
		CHECK(i < NODES);
		strlcpy(tree[i].path, nodes[i].path, sizeof(tree[i].path));
		tree[i].ino = nodes[i].ino;
		tree[i].kind = nodes[i].kind;
	}
	no_rename = no_lookup = no_unlink = NULL;
	hard_linked = renames = 0;
	logged[0] = '\0';
}

/* Whether a starts with the len bytes of b, whatever their case. */
static bool same_start(const char *a, const char *b, size_t len)
{
	size_t i;
	for (i = 0; i < len; i++) {
		if ((a[i] == '\0' && b[i] != '\0') || tolower((unsigned char)a[i]) != tolower((unsigned char)b[i])) {
			return false;
		}
	}
	return true;
}

static int tree_find(const char *path)
{
	int i;
	for (i = 0; i < NODES; i++) {
		if (tree[i].ino != 0 && same_start(tree[i].path, path, strlen(path) + 1)) {
			return i;
		}
	}
	return -1;
}

/* What is stored as exactly this path. */
static int tree_ino(const char *path)
{
	int i = tree_find(path);
	return i == -1 || strcmp(tree[i].path, path) != 0 ? 0 : tree[i].ino;
}

/* The path of name below dirfsp. A directory's descriptor follows its renames: find it by
 * inode, not by the name it was opened with. */
static const char *tree_path(const struct files_struct *dirfsp, const char *name)
{
	static char full[4][256];
	static int turn;
	int ino = dirfsp->fsp_name->st.st_ex_ino, i;
	char *out = full[turn++ % 4];
	if (ino == 0) {
		return name;
	}
	for (i = 0; i < NODES && tree[i].ino != ino; i++) { }
	CHECK(i < NODES);
	snprintf(out, sizeof(full[0]), "%s/%s", tree[i].path, name);
	return out;
}

/* Give what is at from, and all below it, the path to. */
static void tree_move(const char *from, const char *to)
{
	size_t len = strlen(from);
	int j;
	for (j = 0; j < NODES; j++) {
		if (tree[j].ino != 0 && same_start(tree[j].path, from, len) &&
		    (tree[j].path[len] == '/' || tree[j].path[len] == '\0')) {
			char moved[256];
			snprintf(moved, sizeof(moved), "%s%s", to, tree[j].path + len);
			CHECK(strlcpy(tree[j].path, moved, sizeof(tree[j].path)) < sizeof(tree[j].path));
		}
	}
}

/* Another client's smbd, which moves things just before this path is looked up, or looked up
 * again after some times. REMOVED: just after this smbd removed or renamed something. */
#define REMOVED "\n"
static struct { const char *at; int after; const char *moves[3][2]; } other_smbd;

static void other_smbd_runs(const char *path)
{
	int i;
	if (other_smbd.at == NULL || strcmp(path, other_smbd.at) != 0 || other_smbd.after-- > 0) {
		return;
	}
	other_smbd.at = NULL;
	for (i = 0; other_smbd.moves[i][0] != NULL; i++) {
		tree_move(other_smbd.moves[i][0], other_smbd.moves[i][1]);
	}
}

static int tree_fstatat(vfs_handle_struct *h, const struct files_struct *dirfsp,
	const struct smb_filename *name, SMB_STRUCT_STAT *st, int flags)
{
	const char *path = tree_path(dirfsp, name->base_name);
	int i;
	(void)h; (void)flags;
	lookups++;
	other_smbd_runs(path);
	i = tree_find(path);
	if (no_lookup != NULL && strcmp(path, no_lookup) == 0) {
		errno = EACCES;
		return -1;
	}
	if (i == -1) {
		errno = ENOENT;
		return -1;
	}
	*st = (SMB_STRUCT_STAT){ .st_ex_dev = 1, .st_ex_ino = tree[i].ino,
				 .st_ex_nlink = tree[i].ino == hard_linked ? 2 : 1,
				 .st_ex_mode = tree[i].kind == DIR_NODE ? S_IFDIR | 0755 :
					       tree[i].kind == LINK_NODE ? S_IFLNK | 0755 : S_IFREG | 0644 };
	return 0;
}

static int tree_renameat(vfs_handle_struct *h, struct files_struct *srcfsp, const struct smb_filename *src,
	struct files_struct *dstfsp, const struct smb_filename *dst, const struct vfs_rename_how *how)
{
	const char *from = tree_path(srcfsp, src->base_name), *to = tree_path(dstfsp, dst->base_name);
	int i = tree_find(from), old = tree_find(to), above;
	const char *slash = strrchr(to, '/');
	char parent[256], stored[512];
	(void)h; (void)how;
	/* vfs_fruit refuses a source without a stat. */
	CHECK(VALID_STAT(src->st));
	if (i == -1 || (no_rename != NULL && strcmp(from, no_rename) == 0)) {
		errno = i == -1 ? ENOENT : EPERM;
		return -1;
	}
	if (old != -1 && old != i) {
		/* catia must never replace anything but a file with a file. */
		CHECK(tree[old].kind == FILE_NODE && tree[i].kind == FILE_NODE);
		tree[old].ino = 0;
	}
	/* The folder it goes to keeps its own case. */
	snprintf(parent, sizeof(parent), "%.*s", slash == NULL ? 0 : (int)(slash - to), to);
	above = tree_find(parent);
	snprintf(stored, sizeof(stored), "%s%s", above == -1 ? parent : tree[above].path, slash == NULL ? to : slash);
	tree_move(from, stored);
	renames++;
	other_smbd_runs(REMOVED);
	return 0;
}

static int tree_unlinkat(vfs_handle_struct *h, struct files_struct *dirfsp, const struct smb_filename *name, int flags)
{
	const char *path = tree_path(dirfsp, name->base_name);
	int i = tree_find(path), j;
	size_t len = strlen(path);
	(void)h;
	if (name->stream_name != NULL) {
		return 0;
	}
	if (i == -1 || (no_unlink != NULL && strcmp(path, no_unlink) == 0)) {
		errno = i == -1 ? ENOENT : EPERM;
		return -1;
	}
	CHECK((tree[i].kind == DIR_NODE) == (flags == AT_REMOVEDIR));
	for (j = 0; j < NODES; j++) {
		if (tree[j].ino != 0 && same_start(tree[j].path, path, len) && tree[j].path[len] == '/') {
			errno = ENOTEMPTY;
			return -1;
		}
	}
	tree[i].ino = 0;
	other_smbd_runs(REMOVED);
	return 0;
}

/* getattrlist(2) as Apple's kernels answer it. stored_reply spoils the answer one way. */
static enum { GOOD, NOT_FOUND, BAD_OFFSET, EMPTY, TOO_LONG, NO_END, OTHER_NAME } stored_reply;

static int test_getattrlist(const char *path, const void *list, void *reply, size_t size)
{
	static const uint16_t count[2] = { 5, 0 };
	static const uint32_t attrs[5] = { 1 /* ATTR_CMN_NAME */, 0, 0, 0, 0 };
	int i = tree_find(path);
	const char *name = i == -1 ? NULL : strrchr(tree[i].path, '/') ? strrchr(tree[i].path, '/') + 1 : tree[i].path;
	uint32_t head[3];
	CHECK(memcmp(list, count, 4) == 0 && memcmp((const char *)list + 4, attrs, sizeof(attrs)) == 0);
	CHECK(size == 12 + 1024);
	if (i == -1 || stored_reply == NOT_FOUND) {
		errno = ENOENT;
		return -1;
	}
	/* With several names, HFS can answer with any of them. */
	if (stored_reply == OTHER_NAME || tree[i].ino == hard_linked) {
		name = "other";
	}
	if (stored_reply == EMPTY) {
		name = "";
	}
	head[1] = stored_reply == BAD_OFFSET ? 12 : 8;
	head[2] = stored_reply == TOO_LONG ? 1025 : strlen(name) + 1;
	head[0] = 12 + head[2];
	memset(reply, stored_reply == NO_END ? 'x' : 0, size);
	memcpy(reply, head, sizeof(head));
	memcpy((char *)reply + 12, name, strlen(name));
	return 0;
}

/* The names directly below dirfsp, after "." and "..". */
static int read_at;
static struct dirent *tree_readdir(vfs_handle_struct *h, struct files_struct *dirfsp, DIR *dirp)
{
	static struct dirent entry;
	(void)h; (void)dirp;
	for (; read_at < NODES + 2; read_at++) {
		const char *name = read_at == 0 ? "." : read_at == 1 ? ".." : tree[read_at - 2].path;
		const char *below = read_at < 2 ? name : tree_path(dirfsp, "");
		size_t len = strlen(below);
		if (read_at >= 2) {
			if (tree[read_at - 2].ino == 0 || !same_start(name, below, len) || strchr(name + len, '/') != NULL) {
				continue;
			}
			name += len;
		}
		read_at++;
		CHECK(strlcpy(entry.d_name, name, sizeof(entry.d_name)) < sizeof(entry.d_name));
		return &entry;
	}
	return NULL;
}

static int tree_openat(vfs_handle_struct *h, const struct files_struct *dirfsp, const struct smb_filename *name,
	struct files_struct *fsp, const struct vfs_open_how *how)
{
	SMB_STRUCT_STAT st;
	(void)fsp; (void)how;
	/* The descriptor stands for the object found. */
	return tree_fstatat(h, dirfsp, name, &st, 0) == 0 ? (int)st.st_ex_ino : -1;
}

static int tree_mkdirat(vfs_handle_struct *h, struct files_struct *dirfsp, const struct smb_filename *name, mode_t mode)
{
	const char *path = tree_path(dirfsp, name->base_name);
	int i;
	(void)h; (void)mode;
	CHECK(tree_find(path) == -1);
	for (i = 0; i < NODES && tree[i].ino != 0; i++) { }
	CHECK(i < NODES);
	strlcpy(tree[i].path, path, sizeof(tree[i].path));
	tree[i].ino = 99;
	tree[i].kind = DIR_NODE;
	return 0;
}

static int close_result;
static int tree_close(vfs_handle_struct *h, struct files_struct *fsp) { (void)h; (void)fsp; errno = EIO; return close_result; }
static int tree_ftruncate(vfs_handle_struct *h, struct files_struct *fsp, off_t len) { (void)h; (void)fsp; return len < 0 ? -1 : 0; }

/* Stores up to 4 bytes of a write, so a longer one is short; offset -1 fails. */
static ssize_t tree_pwrite(vfs_handle_struct *h, struct files_struct *fsp, const void *data, size_t n, off_t offset)
{
	(void)h; (void)fsp; (void)data;
	return offset < 0 ? -1 : (ssize_t)MIN(n, 4);
}

struct tree_pwrite_state { ssize_t ret; };
static struct tevent_req *tree_pwrite_send(vfs_handle_struct *h, TALLOC_CTX *ctx, struct tevent_context *ev,
	struct files_struct *fsp, const void *data, size_t n, off_t offset)
{
	struct tree_pwrite_state *state = NULL;
	struct tevent_req *req = tevent_req_create(ctx, &state, struct tree_pwrite_state);
	CHECK(req != NULL);
	state->ret = tree_pwrite(h, fsp, data, n, offset);
	tevent_req_done(req);
	return tevent_req_post(req, ev);
}

static ssize_t tree_pwrite_recv(struct tevent_req *req, struct vfs_aio_state *aio)
{
	struct tree_pwrite_state *state = tevent_req_data(req, struct tree_pwrite_state);
	/* tevent never finishes a request that fails with an error of 0. */
	*aio = (struct vfs_aio_state){ .error = state->ret == -1 ? EIO : 0 };
	return state->ret;
}

static struct vfs_fn_pointers tree_fns = {
	.fstatat_fn = tree_fstatat,
	.openat_fn = tree_openat,
	.renameat_fn = tree_renameat,
	.unlinkat_fn = tree_unlinkat,
	.readdir_fn = tree_readdir,
	.mkdirat_fn = tree_mkdirat,
	.close_fn = tree_close,
	.ftruncate_fn = tree_ftruncate,
	.pwrite_fn = tree_pwrite,
	.pwrite_send_fn = tree_pwrite_send,
	.pwrite_recv_fn = tree_pwrite_recv,
	.fchmod_fn = next_fchmod,
};

/* A handle on the object ino, opened under a client's path. */
static struct files_struct *tree_fsp(connection_struct *conn, const char *path, int ino, bool dir)
{
	struct files_struct *fsp = test_fsp(conn, conn, path, dir ? S_IFDIR | 0755 : S_IFREG | 0644);
	fsp->fsp_name->st.st_ex_dev = 1;
	fsp->fsp_name->st.st_ex_ino = ino;
	return fsp;
}

/* Close a handle on path with its save in the given state. */
static void tree_save(connection_struct *conn, struct vfs_handle_struct *cat, const char *path, int ino,
	enum tc_save_state save)
{
	struct files_struct *fsp = tree_fsp(conn, path, ino, false);
	fsp->fsp_flags.tc_save = save;
	CHECK(catia_close(cat, fsp) == close_result);
	/* The caller keeps the client's name. */
	CHECK(strcmp(fsp->fsp_name->base_name, path) == 0);
	TALLOC_FREE(fsp);
}

#define TREE(...) tree_set((const struct node[]){ __VA_ARGS__, { NULL, 0, false } })
#define AT(path, number) CHECK(tree_ino(path) == (number))

static void rename_on_save(TALLOC_CTX *ctx, connection_struct *conn, struct vfs_handle_struct *cat)
{
	struct vfs_rename_how how = { .flags = 0 };
	struct tevent_context *ev = NULL;
	struct tevent_req *req = NULL;
	struct vfs_aio_state aio;
	struct smb_filename *name = NULL, *temp = NULL;
	struct files_struct *fsp = NULL, *base = NULL, *dir = NULL;
	static const enum tc_save_state unsaved[] = { TC_SAVE_NONE, TC_SAVE_STORED, TC_SAVE_FAILED };
	static const struct { size_t n; off_t offset; bool ok; } writes[] = {
		{ 4, 0, true }, { 5, 0, false }, { 4, -1, false },
	};
	static const struct { const char *name; int flags; enum tc_save_state want; } opens[] = {
		{ "f", O_RDWR | O_CREAT | O_EXCL, TC_SAVE_STORED }, { "f", O_RDWR | O_CREAT, TC_SAVE_NONE },
		{ "f", O_RDWR, TC_SAVE_NONE }, { "no", O_RDWR | O_CREAT | O_EXCL, TC_SAVE_NONE },
	};
	size_t i;

	/* A completed save renames the file and every folder above it. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/B" SPC, 2, true }, { "A" DOT "/B" SPC "/f" DOT, 3, false },
	     { "A" DOT "/other" DOT, 4, false });
	tree_save(conn, cat, "A" DOT "/B" SPC "/f" DOT, 3, TC_SAVE_DONE);
	AT("A.", 1); AT("A./B ", 2); AT("A./B /f.", 3); AT("A./other" DOT, 4);
	CHECK(renames == 3);
	/* Again: everything has its real name, and nothing happens. */
	tree_save(conn, cat, "A" DOT "/B" SPC "/f" DOT, 3, TC_SAVE_DONE);
	CHECK(renames == 3);
	/* A file with any other name still renames the folders above it. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false });
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A.", 1); AT("A./f", 2);

	/* Reading, a dropped connection, a failed write, a failed close. */
	TREE({ "f" DOT, 1, false });
	for (i = 0; i < ARRAY_SIZE(unsaved); i++) {
		tree_save(conn, cat, "f" DOT, 1, unsaved[i]);
	}
	close_result = -1;
	tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
	CHECK(errno == EIO);
	close_result = 0;
	/* An attribute or resource fork. */
	base = tree_fsp(conn, "f" DOT, 1, false);
	fsp = tree_fsp(conn, "f" DOT, 1, false);
	fsp->base_fsp = base;
	fsp->fsp_flags.tc_save = TC_SAVE_DONE;
	CHECK(catia_close(cat, fsp) == 0);
	fsp->base_fsp = NULL;
	TALLOC_FREE(fsp);
	TALLOC_FREE(base);
	/* The path names another object: another share's root, or someone was faster. */
	tree_save(conn, cat, "f" DOT, 7, TC_SAVE_DONE);
	CHECK(renames == 0);
	AT("f" DOT, 1);
	/* U+F029 alone and "." U+F029 are no folders to rename to "." and "..". */
	TREE({ DOT, 1, true }, { DOT "/." DOT, 2, true }, { DOT "/." DOT "/f", 3, false });
	tree_save(conn, cat, DOT "/." DOT "/f", 3, TC_SAVE_DONE);
	CHECK(renames == 0);

	/* A file replaces what AFP stored under the real name, and only that. */
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "f" SPC, 3, false });
	tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
	AT("f.", 1); AT("f" DOT, 0); AT("f" SPC, 3);
	/* A folder is moved aside with what it holds, to a name that is free. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A.", 3, true }, { "A./old", 4, false });
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A.", 1); AT("A./f", 2); AT("A. (AFP)", 3); AT("A. (AFP)/old", 4); AT("A" DOT, 0);
	TREE({ "A" SPC, 1, true }, { "A" SPC "/f", 2, false }, { "A ", 3, true }, { "A (AFP)", 4, true });
	tree_save(conn, cat, "A" SPC "/f", 2, TC_SAVE_DONE);
	AT("A ", 1); AT("A /f", 2); AT("A (AFP)", 4); AT("A (AFP 2)", 3);
	/* So is a folder in a file's way, and a file in a folder's. */
	TREE({ "f" DOT, 1, false }, { "f.", 2, true }, { "f./old", 3, false });
	tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
	AT("f.", 1); AT("f. (AFP)", 2); AT("f. (AFP)/old", 3);
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A.", 3, false });
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A.", 1); AT("A./f", 2); AT("A. (AFP)", 3);

	/* So is a file in the way of a link to a folder, and a link in a file's. */
	TREE({ "L" DOT, 1, LINK_NODE }, { "L" DOT "/f", 2, false }, { "L.", 3, false });
	tree_save(conn, cat, "L" DOT "/f", 2, TC_SAVE_DONE);
	AT("L.", 1); AT("L. (AFP)", 3);
	TREE({ "f" DOT, 1, false }, { "f.", 2, LINK_NODE });
	tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
	AT("f.", 1); AT("f. (AFP)", 2);

	/* What cannot be renamed keeps its name, and the rest is still renamed. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f" DOT, 2, false });
	no_rename = "A" DOT;
	tree_save(conn, cat, "A" DOT "/f" DOT, 2, TC_SAVE_DONE);
	AT("A" DOT, 1); AT("A" DOT "/f.", 2);
	/* An AFP folder that cannot be moved aside is left alone, and so is a name that cannot be
	 * looked up: what it holds is unknown. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A.", 3, true });
	no_rename = "A.";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A" DOT, 1); AT("A.", 3);
	no_rename = NULL;
	no_lookup = "A. (AFP)";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A" DOT, 1); AT("A.", 3);
	no_lookup = "A.";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	AT("A" DOT, 1); AT("A.", 3);
	CHECK(renames == 0);

	/* Two clients save in one folder. The other smbd renames it just before this one looks for
	 * what holds the real name: that is this folder, not one to move aside. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false });
	other_smbd.moves[0][0] = "A" DOT; other_smbd.moves[0][1] = "A.";
	other_smbd.moves[1][0] = NULL;
	other_smbd.at = "A.";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	CHECK(other_smbd.at == NULL && renames == 0);
	AT("A.", 1); AT("A./f", 2);
	/* Or it also moved the AFP folder aside, after this one saw that: what this one then moves
	 * is the folder itself, which goes back. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A.", 3, true });
	other_smbd.moves[0][0] = "A."; other_smbd.moves[0][1] = "A. (AFP)";
	other_smbd.moves[1][0] = "A" DOT; other_smbd.moves[1][1] = "A.";
	other_smbd.at = "A. (AFP)";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	CHECK(other_smbd.at == NULL && renames == 2);
	AT("A.", 1); AT("A./f", 2); AT("A. (AFP)", 3); AT("A. (AFP 2)", 0);
	CHECK(logged[0] == '\0');
	/* If it cannot go back, the log says where it is. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A.", 3, true });
	other_smbd.at = "A. (AFP)";
	no_rename = "A. (AFP 2)";
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	CHECK(other_smbd.at == NULL && renames == 1);
	AT("A.", 0); AT("A. (AFP)", 3); AT("A. (AFP 2)", 1); AT("A. (AFP 2)/f", 2);
	CHECK(strstr(logged, "\"A.\" is left as \"A. (AFP 2)\"") != NULL);
	/* It renames the folder while this one looks up a path, or opens or stats what it found: each
	 * still finds the file, whatever its name. */
	{
		static const struct { const char *path, *disk, *at; int after; } races[] = {
			{ "A" DOT "/f" DOT, "A" DOT "/f" DOT, "A" DOT "/f" DOT, 0 }, /* between the two lookups */
			{ "A" DOT "/f" DOT, "A" DOT "/f" DOT, "A" DOT "/f" DOT, 1 }, /* after both */
			{ "A" DOT "/f" DOT, "A" DOT "/f.", "A" DOT "/f" DOT, 0 },
			{ "A" DOT "/f" DOT, "A" DOT "/f.", "A" DOT "/f.", 0 },
			{ "A" DOT "/f", "A" DOT "/f", "A" DOT "/f", 0 },
		};
		struct files_struct *root = conn->cwd_fsp;
		struct vfs_open_how open_how = { .flags = O_RDONLY };
		SMB_STRUCT_STAT st;
		other_smbd.moves[0][0] = "A" DOT; other_smbd.moves[0][1] = "A.";
		other_smbd.moves[1][0] = NULL;
		for (i = 0; i < 2 * ARRAY_SIZE(races); i++) {
			struct smb_filename path = { .base_name = discard_const_p(char, races[i / 2].path) };
			TREE({ "A" DOT, 1, true }, { races[i / 2].disk, 2, false });
			other_smbd.at = races[i / 2].at;
			other_smbd.after = races[i / 2].after;
			if (i % 2 == 0) {
				CHECK(catia_fstatat(cat, root, &path, &st, 0) == 0 && st.st_ex_ino == 2);
			} else {
				fsp = tree_fsp(conn, races[i / 2].path, 2, false);
				CHECK(catia_openat(cat, root, &path, fsp, &open_how) == 2);
				TALLOC_FREE(fsp);
			}
			CHECK(other_smbd.at == NULL);
			AT("A.", 1);
		}
		/* A handle's own path goes to the modules below, which cannot look it up again. */
		TREE({ "A" DOT, 1, true }, { "A" DOT "/f" DOT, 2, false });
		other_smbd.at = "A" DOT "/f" DOT;
		other_smbd.after = 0;
		fsp = tree_fsp(conn, "A" DOT "/f" DOT, 2, false);
		CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A./f" DOT) == 0);
		TALLOC_FREE(fsp);
		/* What is not there is not found, however often it is looked for. */
		TREE({ "A" DOT, 1, true });
		{
			struct smb_filename path = { .base_name = discard_const_p(char, "A" DOT "/f" DOT) };
			CHECK(catia_fstatat(cat, root, &path, &st, 0) == -1 && errno == ENOENT);
		}
	}

	/* A program saves by renaming a new file over the old one. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f" DOT, 2, false }, { "A" DOT "/f.", 3, false }, { "A" DOT "/tmp", 4, false });
	dir = tree_fsp(conn, "A" DOT, 1, true);
	name = synthetic_smb_fname(ctx, "f" DOT, NULL, NULL, 0, 0);
	temp = synthetic_smb_fname(ctx, "tmp", NULL, NULL, 0, 0);
	CHECK(name != NULL && temp != NULL);
	temp->st = (SMB_STRUCT_STAT){ .st_ex_dev = 1, .st_ex_ino = 4, .st_ex_mode = S_IFREG | 0644, .st_ex_nlink = 1 };
	/* The client's rename fails: the AFP file is still there. */
	no_rename = "A" DOT "/tmp";
	CHECK(catia_renameat(cat, dir, temp, dir, name, &how) == -1 && errno == EPERM);
	AT("A" DOT "/f" DOT, 2); AT("A" DOT "/f.", 3);
	no_rename = NULL;
	CHECK(catia_renameat(cat, dir, temp, dir, name, &how) == 0);
	AT("A.", 1); AT("A./f.", 4); AT("A./f" DOT, 0); AT("A./tmp", 0);
	/* A new folder renames the folders above it; its own name is new. */
	TREE({ "A" DOT, 1, true });
	CHECK(catia_mkdirat(cat, dir, name, 0755) == 0);
	AT("A.", 1); AT("A./f.", 99);

	/* Only the last character changes: the rest stays as it is on disk, however the client spells
	 * it, and so does the name of what is moved aside. */
	TREE({ "My Docs" DOT, 1, true }, { "My Docs" DOT "/NoTes" SPC, 2, false }, { "MY DOCS.", 3, true },
	     { "My Docs" DOT "/NOTES ", 4, false });
	tree_save(conn, cat, "my docs" DOT "/notes" SPC, 2, TC_SAVE_DONE);
	AT("My Docs.", 1); AT("My Docs./NoTes ", 2); AT("MY DOCS. (AFP)", 3);
	CHECK(tree_find("My Docs./notes" SPC) == -1);
	/* A file with several names can be known by another one: it gets the client's. */
	TREE({ "NoTes" DOT, 1, false });
	hard_linked = 1;
	tree_save(conn, cat, "notes" DOT, 1, TC_SAVE_DONE);
	AT("notes.", 1);
	/* Without a good answer from the disk nothing is renamed or moved aside. */
	for (i = NOT_FOUND; i <= OTHER_NAME; i++) {
		TREE({ "My" DOT, 1, true }, { "My" DOT "/f", 2, false }, { "My.", 3, true });
		stored_reply = i;
		tree_save(conn, cat, "my" DOT "/f", 2, TC_SAVE_DONE);
		CHECK(renames == 0);
		AT("My" DOT, 1); AT("My.", 3);
		TREE({ "f" DOT, 1, false });
		stored_reply = i;
		tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
		stored_reply = GOOD;
		CHECK(renames == 0);
	}
	/* Both names can be links to one file: it already has the real one. */
	TREE({ "f" DOT, 1, false }, { "f.", 1, false });
	hard_linked = 1;
	tree_save(conn, cat, "f" DOT, 1, TC_SAVE_DONE);
	CHECK(renames == 0);

	/* A handle opened before the renames acts on the new path; the client's name stays. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f", 2, false }, { "A" DOT "/open" DOT, 3, false });
	fsp = tree_fsp(conn, "A" DOT "/open" DOT, 3, false);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A" DOT "/open" DOT) == 0);
	tree_save(conn, cat, "A" DOT "/f", 2, TC_SAVE_DONE);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A./open" DOT) == 0);
	CHECK(strcmp(fsp->fsp_name->base_name, "A" DOT "/open" DOT) == 0);
	tree_save(conn, cat, "A" DOT "/open" DOT, 3, TC_SAVE_DONE);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A./open.") == 0);
	TALLOC_FREE(fsp);
	/* From another working directory neither path is there: the known one stays. */
	TREE({ "A" DOT, 1, true });
	fsp = tree_fsp(conn, "A" DOT, 1, true);
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A" DOT) == 0);
	TREE({ "elsewhere", 5, true });
	CHECK(catia_fchmod(cat, fsp, 0600) == 0 && strcmp(next_seen, "A" DOT) == 0);
	TALLOC_FREE(fsp);

	/* What counts as stored data: whole writes and truncates; one failure spoils the save. */
	ev = tevent_context_init(ctx);
	CHECK(ev != NULL);
	fsp = tree_fsp(conn, "f", 1, false);
	for (i = 0; i < ARRAY_SIZE(writes); i++) {
		enum tc_save_state want = writes[i].ok ? TC_SAVE_STORED : TC_SAVE_FAILED;
		fsp->fsp_flags.tc_save = TC_SAVE_NONE;
		(void)catia_pwrite(cat, fsp, "12345", writes[i].n, writes[i].offset);
		CHECK(fsp->fsp_flags.tc_save == want);
		fsp->fsp_flags.tc_save = TC_SAVE_NONE;
		req = catia_pwrite_send(cat, ctx, ev, fsp, "12345", writes[i].n, writes[i].offset);
		CHECK(req != NULL && tevent_req_poll(req, ev));
		(void)catia_pwrite_recv(req, &aio);
		TALLOC_FREE(req);
		CHECK(fsp->fsp_flags.tc_save == want);
	}
	CHECK(catia_pwrite(cat, fsp, "1234", 4, 0) == 4 && fsp->fsp_flags.tc_save == TC_SAVE_FAILED);
	fsp->fsp_flags.tc_save = TC_SAVE_NONE;
	CHECK(catia_ftruncate(cat, fsp, 0) == 0 && fsp->fsp_flags.tc_save == TC_SAVE_STORED);
	CHECK(catia_ftruncate(cat, fsp, -1) == -1 && fsp->fsp_flags.tc_save == TC_SAVE_FAILED);
	/* So does making a file, even an empty one, but not opening one. */
	for (i = 0; i < ARRAY_SIZE(opens); i++) {
		struct vfs_open_how open_how = { .flags = opens[i].flags };
		struct smb_filename file = { .base_name = discard_const_p(char, opens[i].name) };
		TREE({ "f", 1, false });
		fsp->fsp_flags.tc_save = TC_SAVE_NONE;
		(void)catia_openat(cat, conn->cwd_fsp, &file, fsp, &open_how);
		CHECK(fsp->fsp_flags.tc_save == opens[i].want);
	}
	TALLOC_FREE(fsp);
	TALLOC_FREE(ev);
	TALLOC_FREE(temp);
	TALLOC_FREE(name);
	TALLOC_FREE(dir);
}

/* The client removes path, or renames it to another. */
static int tree_remove(connection_struct *conn, struct vfs_handle_struct *cat, const char *path, bool dir)
{
	struct smb_filename name = { .base_name = discard_const_p(char, path) };
	int ret = catia_unlinkat(cat, conn->cwd_fsp, &name, dir ? AT_REMOVEDIR : 0);
	CHECK(strcmp(name.base_name, path) == 0);
	return ret;
}

static int tree_rename(connection_struct *conn, struct vfs_handle_struct *cat, const char *from, const char *to)
{
	struct smb_filename src = { .base_name = discard_const_p(char, from) };
	struct smb_filename dst = { .base_name = discard_const_p(char, to) };
	struct vfs_rename_how how = { .flags = 0 };
	src.st = (SMB_STRUCT_STAT){ .st_ex_nlink = 1 };
	return catia_renameat(cat, conn->cwd_fsp, &src, conn->cwd_fsp, &dst, &how);
}

/* What a client sees in dir, "/" between the names. */
static const char *tree_list(struct vfs_handle_struct *cat, struct files_struct *dir)
{
	static char seen[256];
	struct dirent *entry = NULL;
	seen[0] = '\0';
	read_at = 0;
	while ((entry = catia_readdir(cat, dir, NULL)) != NULL) {
		strlcat(seen, entry->d_name, sizeof(seen));
		strlcat(seen, "/", sizeof(seen));
	}
	return seen;
}

/* A name that hides another file server's: a file and its older version go together, and
 * anything else that was hidden is moved aside. */
static void hidden_names(TALLOC_CTX *ctx, connection_struct *conn, struct vfs_handle_struct *cat)
{
	static const int kinds[][2] = { /* the old one, the one it hides */
		{ DIR_NODE, DIR_NODE }, { DIR_NODE, FILE_NODE }, { FILE_NODE, DIR_NODE },
		{ LINK_NODE, FILE_NODE }, { FILE_NODE, LINK_NODE }, { LINK_NODE, LINK_NODE },
	};
	struct smb_filename *stream = NULL;
	struct files_struct *dir = NULL;
	size_t i;

	/* Removed, or renamed: here, into another folder, or onto another file. */
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "f" SPC, 3, false }, { "f ", 4, false });
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0);
	AT("f" DOT, 0); AT("f.", 0); AT("f" SPC, 3); AT("f ", 4);
	CHECK(strstr(logged, "removed the file stored as \"f.\"") != NULL);
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "d", 3, true }, { "g", 4, false });
	CHECK(tree_rename(conn, cat, "f" DOT, "new") == 0);
	AT("new", 1); AT("f.", 0); AT("f" DOT, 0);
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "d", 3, true });
	CHECK(tree_rename(conn, cat, "f" DOT, "d/f" DOT) == 0);
	AT("d/f.", 1); AT("f.", 0);
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "g", 4, false });
	CHECK(tree_rename(conn, cat, "f" DOT, "g") == 0);
	AT("g", 1); AT("f.", 0);
	/* The rename converts the folder that holds both. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f" DOT, 2, false }, { "A" DOT "/f.", 3, false });
	CHECK(tree_rename(conn, cat, "A" DOT "/f" DOT, "A" DOT "/g") == 0);
	AT("A.", 1); AT("A./g", 2); AT("A./f.", 0);
	/* Only the capitals change: the renamed one takes the name. */
	TREE({ "f" DOT, 1, false }, { "f.", 2, false });
	CHECK(tree_rename(conn, cat, "f" DOT, "F" DOT) == 0);
	AT("F.", 1); CHECK(tree_find("f" DOT) == -1);
	TREE({ "f" DOT, 1, true }, { "f.", 2, true });
	CHECK(tree_rename(conn, cat, "f" DOT, "F" DOT) == 0);
	AT("F.", 1); AT("f. (AFP)", 2);

	/* Folders, links, and one of each: moved aside with what they hold, or empty. */
	for (i = 0; i < 2 * ARRAY_SIZE(kinds); i++) {
		TREE({ "x" DOT, 1, kinds[i / 2][0] }, { "x.", 2, kinds[i / 2][1] });
		if (i % 2 == 0) {
			CHECK(tree_remove(conn, cat, "x" DOT, kinds[i / 2][0] == DIR_NODE) == 0);
		} else {
			CHECK(tree_rename(conn, cat, "x" DOT, "new") == 0);
			AT("new", 1);
		}
		AT("x. (AFP)", 2); AT("x.", 0); AT("x" DOT, 0);
	}
	TREE({ "D" DOT, 1, true }, { "D.", 2, true }, { "D./f", 3, false }, { "D. (AFP)", 4, true });
	CHECK(tree_remove(conn, cat, "D" DOT, true) == 0);
	AT("D. (AFP 2)", 2); AT("D. (AFP 2)/f", 3); AT("D. (AFP)", 4);
	/* It keeps its own capitals, or the client's if the disk does not tell. */
	TREE({ "D" DOT, 1, true }, { "D.", 2, true });
	CHECK(tree_remove(conn, cat, "d" DOT, true) == 0);
	AT("D. (AFP)", 2);
	for (i = NOT_FOUND; i <= NO_END; i++) {
		TREE({ "D" DOT, 1, true }, { "D.", 2, true });
		stored_reply = i;
		CHECK(tree_remove(conn, cat, "d" DOT, true) == 0);
		stored_reply = GOOD;
		AT("d. (AFP)", 2);
	}
	/* Both names of one file go. */
	TREE({ "f" DOT, 1, false }, { "f.", 1, false });
	hard_linked = 1;
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0);
	AT("f.", 0);

	/* Nothing changed: the client's call failed, or removed only an attribute. */
	TREE({ "D" DOT, 1, true }, { "D" DOT "/f", 2, false }, { "D.", 3, true }, { "f" DOT, 4, false }, { "f.", 5, false });
	CHECK(tree_remove(conn, cat, "D" DOT, true) == -1 && errno == ENOTEMPTY);
	no_rename = no_unlink = "f" DOT;
	CHECK(tree_remove(conn, cat, "f" DOT, false) == -1 && errno == EPERM);
	CHECK(tree_rename(conn, cat, "f" DOT, "g") == -1 && errno == EPERM);
	stream = synthetic_smb_fname(ctx, "f" DOT, ":com.apple.metadata", NULL, 0, 0);
	lookups = 0;
	CHECK(stream != NULL && catia_unlinkat(cat, conn->cwd_fsp, stream, 0) == 0 && lookups == 1);
	TALLOC_FREE(stream);
	AT("D.", 3); AT("f" DOT, 4); AT("f.", 5);
	CHECK(renames == 0);
	/* A name that hides nothing. */
	TREE({ "f.", 1, false }, { "g" DOT, 2, false }, { "g", 3, false });
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0 && tree_remove(conn, cat, "g" DOT, false) == 0);
	AT("f.", 0); AT("g" DOT, 0); AT("g", 3);
	/* The code point inside a name is just a character: one lookup, for the name itself. */
	TREE({ "x" DOT "yz.", 1, false }, { "x" DOT ".", 2, false });
	lookups = 0;
	CHECK(tree_remove(conn, cat, "x" DOT "yz" DOT, false) == 0 && lookups == 1);
	AT("x" DOT "yz.", 0); AT("x" DOT ".", 2);
	/* What cannot be removed or moved aside stays, and the client's call still succeeded. */
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "D" DOT, 3, true }, { "D.", 4, true });
	no_unlink = "f.";
	no_rename = "D.";
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0 && tree_remove(conn, cat, "D" DOT, true) == 0);
	AT("f.", 2); AT("D.", 4);
	CHECK(strstr(logged, "\"f.\" is no longer hidden") != NULL && strstr(logged, "\"D.\" is no longer hidden") != NULL);

	/* Another client stores a new file under the name as soon as it is free, or over the hidden
	 * one: that is no older version of anything. */
	TREE({ "f" DOT, 1, false }, { "tmp", 9, false });
	other_smbd.moves[0][0] = "tmp"; other_smbd.moves[0][1] = "f.";
	other_smbd.moves[1][0] = NULL;
	other_smbd.after = 0;
	other_smbd.at = REMOVED;
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0);
	CHECK(other_smbd.at == NULL);
	AT("f.", 9);
	TREE({ "f" DOT, 1, false }, { "tmp", 9, false });
	other_smbd.at = REMOVED;
	CHECK(tree_rename(conn, cat, "f" DOT, "g") == 0);
	AT("f.", 9); AT("g", 1);
	TREE({ "f" DOT, 1, false }, { "f.", 2, false }, { "tmp", 9, false });
	other_smbd.moves[0][0] = "f."; other_smbd.moves[0][1] = "replaced";
	other_smbd.moves[1][0] = "tmp"; other_smbd.moves[1][1] = "f.";
	other_smbd.moves[2][0] = NULL;
	other_smbd.at = REMOVED;
	CHECK(tree_remove(conn, cat, "f" DOT, false) == 0);
	AT("f.", 9);
	/* Its save renames the folder above: what was hidden is still found. */
	TREE({ "A" DOT, 1, true }, { "A" DOT "/f" DOT, 2, false }, { "A" DOT "/f.", 3, false });
	other_smbd.moves[0][0] = "A" DOT; other_smbd.moves[0][1] = "A.";
	other_smbd.moves[1][0] = NULL;
	other_smbd.at = REMOVED;
	CHECK(tree_remove(conn, cat, "A" DOT "/f" DOT, false) == 0);
	AT("A.", 1); AT("A./f.", 0);

	/* A file is listed once, by the name that opens; everything else is listed. */
	TREE({ "d", 1, true }, { "d/f" DOT, 2, false }, { "d/f.", 3, false }, { "d/g ", 4, false }, { "d/g" SPC, 5, false },
	     { "d/h.", 6, false }, { "d/D" DOT, 7, true }, { "d/D.", 8, true }, { "d/x" DOT, 9, false }, { "d/x.", 10, true },
	     { "d/i" SPC, 11, false }, { "d/i.", 12, false });
	dir = tree_fsp(conn, "d", 1, true);
	CHECK(strcmp(tree_list(cat, dir), "./../f" DOT "/g" SPC "/h./D" DOT "/D./x" DOT "/x./i" SPC "/i./") == 0);
	/* What cannot be looked up is listed. */
	no_lookup = "d/f" DOT;
	CHECK(strstr(tree_list(cat, dir), "/f./") != NULL);

	/* On a share without the mapping the two are different names to its clients. */
	conn->params->service = UNMAPPED_SNUM;
	no_lookup = NULL;
	CHECK(strstr(tree_list(cat, dir), "/f" DOT "/f./") != NULL);
	CHECK(tree_remove(conn, cat, "d/f" DOT, false) == 0);
	AT("d/f" DOT, 0); AT("d/f.", 3);
	conn->params->service = 1;
	TALLOC_FREE(dir);
}

int main(int argc, char **argv)
{
	TALLOC_CTX *frame = talloc_stackframe();

	CHECK(argc == 2);
	CHECK(strcmp(argv[1], "catia_links") == 0 || strcmp(argv[1], "dot_space_names") == 0 ||
	      strcmp(argv[1], "rename_on_save") == 0 || strcmp(argv[1], "hidden_names") == 0 ||
	      strcmp(argv[1], "all") == 0);
	if (strcmp(argv[1], "catia_links") != 0) {
		connection_struct *conn = talloc_zero(frame, connection_struct);
		struct vfs_handle_struct *next = talloc_zero(frame, struct vfs_handle_struct);
		struct vfs_handle_struct *cat = talloc_zero(frame, struct vfs_handle_struct);
		struct files_struct *dir = NULL;
		CHECK(conn != NULL && next != NULL && cat != NULL);
		conn->params = talloc_zero(conn, struct share_params);
		CHECK(conn->params != NULL);
		conn->params->service = 1;
		next->conn = cat->conn = conn;
		next->fns = &next_fns;
		cat->fns = &vfs_catia_fns;
		cat->next = next;
		conn->cwd_fsp = test_fsp(conn, conn, ".", S_IFDIR | 0755);
		dir = test_fsp(conn, conn, "d", S_IFDIR | 0755);
		if (strcmp(argv[1], "dot_space_names") == 0 || strcmp(argv[1], "all") == 0) {
			dot_space_names(frame, conn, cat, dir);
		}
		next->fns = &tree_fns;
		debug_set_callback(NULL, test_log);
		if (strcmp(argv[1], "rename_on_save") == 0 || strcmp(argv[1], "all") == 0) {
			rename_on_save(frame, conn, cat);
		}
		if (strcmp(argv[1], "hidden_names") == 0 || strcmp(argv[1], "all") == 0) {
			hidden_names(frame, conn, cat);
		}
		TALLOC_FREE(dir);
		TALLOC_FREE(conn->cwd_fsp);
	}
	if (strcmp(argv[1], "catia_links") == 0 || strcmp(argv[1], "all") == 0) {
		/* "x:y" and "a*b" as macOS sends them: U+F022 and U+F021, UTF-8 encoded. */
		connection_struct *conn = talloc_zero(frame, connection_struct);
		struct vfs_handle_struct *next = talloc_zero(frame, struct vfs_handle_struct);
		struct vfs_handle_struct *cat = talloc_zero(frame, struct vfs_handle_struct);
		struct smb_filename target = { .base_name = discard_const_p(char, "t") };
		struct smb_filename *mac = synthetic_smb_fname(frame, "x\xef\x80\xa2y", NULL, NULL, 0, 0);
		struct smb_filename *plain = synthetic_smb_fname(frame, "plain", NULL, NULL, 0, 0);
		struct files_struct *dir = NULL, *lnk = NULL;
		char buf[8];
		CHECK(conn != NULL && next != NULL && cat != NULL && mac != NULL && plain != NULL);
		conn->params = talloc_zero(conn, struct share_params);
		CHECK(conn->params != NULL);
		conn->params->service = 1;
		next->conn = cat->conn = conn;
		next->fns = &next_fns;
		cat->fns = &vfs_catia_fns;
		cat->next = next;
		dir = test_fsp(conn, conn, "d", S_IFDIR | 0755);
		/* Reading and creating a link reach the name on disk; the caller's name is kept. */
		CHECK(catia_readlinkat(cat, dir, mac, buf, sizeof(buf)) == 1 && strcmp(next_seen, "x:y") == 0);
		CHECK(catia_symlinkat(cat, &target, dir, mac) == 0 && strcmp(next_seen, "x:y") == 0);
		CHECK(strcmp(mac->base_name, "x\xef\x80\xa2y") == 0);
		CHECK(catia_readlinkat(cat, dir, plain, buf, sizeof(buf)) == 1 && strcmp(next_seen, "plain") == 0);
		/* A link opened as itself has no fd: its xattr backend reaches it by (mapped) path. */
		lnk = test_fsp(conn, conn, "d/x\xef\x80\xa2y", S_IFLNK | 0755);
		CHECK(catia_fgetxattr(cat, lnk, "user.a\xef\x80\xa1" "b", NULL, 0) == 0);
		CHECK(strcmp(next_seen, "d/x:y|user.a*b") == 0);
		CHECK(catia_fsetxattr(cat, lnk, "user.k", "v", 1, 0) == 0 && strcmp(next_seen, "d/x:y|user.k") == 0);
		CHECK(catia_fremovexattr(cat, lnk, "user.k") == 0 && strcmp(next_seen, "d/x:y|user.k") == 0);
		/* After each call the handle keeps the name the client knows it by. */
		CHECK(strcmp(lnk->fsp_name->base_name, "d/x\xef\x80\xa2y") == 0);

		/*
		 * Link targets: a client's "x<U+F022>y" is "x:y" on disk, a mapped '\\' is a
		 * literal '\\' in a name, and '/' separators are never touched.
		 */
		conn->vfs_handles = cat;
		{
			char *t = talloc_strdup(frame, "../d/x\xef\x80\xa2y/a\xef\x80\xa6" "b\xef\x80\xa1");
			CHECK(t != NULL);
			CHECK(NT_STATUS_IS_OK(tc_native_links_map_target(conn, frame, &t, vfs_translate_to_unix)));
			CHECK(strcmp(t, "../d/x:y/a\\b*") == 0);
			CHECK(NT_STATUS_IS_OK(tc_native_links_map_target(conn, frame, &t,
									 vfs_translate_to_windows)));
			CHECK(strcmp(t, "../d/x\xef\x80\xa2y/a\xef\x80\xa6" "b\xef\x80\xa1") == 0);
			TALLOC_FREE(t);
			t = talloc_strdup(frame, "plain/target");
			CHECK(t != NULL);
			CHECK(NT_STATUS_IS_OK(tc_native_links_map_target(conn, frame, &t, vfs_translate_to_unix)));
			CHECK(strcmp(t, "plain/target") == 0);
			TALLOC_FREE(t);
		}
		/*
		 * FSCTL_GET_REPARSE_POINT: Windows and macOS read the target in their own names,
		 * mapped before the separators turn into '\\' (macOS maps both back itself), so
		 * a literal '\\' on disk cannot pass for a separator.
		 */
		CHECK(strcmp(client_target(frame, lnk, "d/x:y/a\\b"),
			     "d\\x\xef\x80\xa2y\\a\xef\x80\xa6" "b") == 0);
		CHECK(strcmp(client_target(frame, lnk, "plain/t"), "plain\\t") == 0);
		/* POSIX clients get the bytes on disk. */
		lnk->fsp_flags.posix_open = true;
		CHECK(strcmp(client_target(frame, lnk, "d/x:y/a\\b"), "d/x:y/a\\b") == 0);
		lnk->fsp_flags.posix_open = false;
		/* With native links off, upstream behavior: the target unchanged. */
		links_enabled = false;
		CHECK(strcmp(client_target(frame, lnk, "d/x:y/a\\b"), "d/x:y/a\\b") == 0);
		links_enabled = true;
		conn->vfs_handles = NULL;
		TALLOC_FREE(lnk);
		TALLOC_FREE(dir);
	}
	TALLOC_FREE(frame);
	return 0;
}
