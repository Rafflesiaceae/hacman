/* Cache cleanup: keeps the cache directory bounded without a timer or daemon.
 *
 * Deleting a large work directory can take minutes, and nobody should wait
 * for that, neither an install that just invalidated its slot nor the program
 * a shim is about to exec. Every deletion therefore happens in two phases:
 *
 *   1. rename(<key>.work, <key>.trash-<random>), instant and atomic. From that
 *      moment the slot is empty and a new install can start right away.
 *   2. Removing the trash tree, in a detached, low-priority worker process.
 *
 * Nothing ever reads from trash, so a worker that is killed halfway leaves a
 * state the next worker simply continues from.
 *
 * The worker is detached as far as a process can be: double fork, so it is
 * not a child of the program hacman execs next (a `wait` there must not wait
 * for it); setsid(), so a terminal's Ctrl-C or timeout(1) killing the
 * caller's process group does not hit it; standard descriptors on /dev/null
 * and every other descriptor closed, so a caller reading hacman's output
 * through a pipe sees EOF as soon as the program it ran exits.
 *
 * At most once a day, a run also starts a full pass that removes the slots
 * nobody can reach any more:
 *
 *   p-<hash>      the project file the slot is named after has been missing
 *                 for 7 days (a moved checkout or a removed worktree);
 *   c-<hash>      standard input or a pipe that has not been used for 30
 *                 days (cache hits touch the record's mtime);
 *   url-, cmd-    slots of hacman versions before path-keyed slots;
 *   <key>.work    or <key>.lock without a record, left by failed or
 *                 interrupted setups;
 *   <key>.tmp.N   record writes interrupted more than an hour ago;
 *   *.trash-*     always.
 *
 * Anything the pass does not fully understand - an unknown record format, a
 * source line that does not hash to the slot's name, a source it cannot stat
 * for another reason than "missing" - is kept and logged, never guessed at.
 * A slot is only removed while holding its update lock, after re-checking
 * the rule, in an order that leaves a state the next pass completes if the
 * worker dies at any point.
 *
 * <cache>/gc.stamp (only its mtime matters) says when the last full pass
 * started, so the hot path decides with one stat(). <cache>/gc.state holds
 * since when each missing source has been missing. Workers serialize on
 * <cache>/gc.lock and report into <cache>/gc.log, which every full pass
 * starts afresh. HACMAN_GC=0 disables the background work: trash is then
 * removed in the foreground, and `hacman --gc` still runs a pass on demand.
 * Nested runs (HACMAN_NAME is set) never start a full pass themselves. */

#define _GNU_SOURCE
#include "hacman.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif

#define GC_LOCK_NAME  "gc.lock"
#define GC_LOG_NAME   "gc.log"
#define GC_STAMP_NAME "gc.stamp"
#define GC_STATE_NAME "gc.state"
#define GC_STATE_TMP  "gc.state.tmp"
#define GC_STATE_HEAD "#hacman-gc-state 1\n"
#define GC_KEY_HEX    16

/* The cleanup's fixed policy. */
#define GC_INTERVAL     (24L * 3600)      /* between full passes            */
#define GC_MISSING_KEEP (7L * 24 * 3600)  /* p- slot after its source left  */
#define GC_UNUSED_KEEP  (30L * 24 * 3600) /* c- slot after its last use     */
#define GC_TMP_KEEP     3600L             /* interrupted record write       */

/* What a worker process does. */
typedef enum {
    GC_MODE_TRASH = 0, /* remove trash only, after waiting for other workers */
    GC_MODE_FULL       /* the daily pass, unless another worker is running   */
} gc_mode;

/* The kinds of slot names the cleanup recognises. Anything else in the cache
 * directory is never touched. */
typedef enum { GC_KEY_P = 0, GC_KEY_C, GC_KEY_URL, GC_KEY_CMD } gc_key_kind;

/* What one directory entry of a slot is. */
typedef enum {
    GC_ENTRY_RECORD = 0, /* <key>                 */
    GC_ENTRY_WORK,       /* <key>.work            */
    GC_ENTRY_LOCK,       /* <key>.lock            */
    GC_ENTRY_TMP,        /* <key>.tmp.<pid>       */
    GC_ENTRY_TRASH       /* <key>.trash-<random>  */
} gc_entry_kind;

/* Where log lines go: gc.log, and in the foreground also stdout. */
static int log_fd = -1;
static int log_stdout;

int hm_gc_enabled(void)
{
    const char *value = hm_env_get()->gc;
    return value == NULL || strcmp(value, "0") != 0;
}

static void gc_log(const char *fmt, ...)
{
    va_list ap;

    if (log_fd >= 0) {
        va_start(ap, fmt);
        vdprintf(log_fd, fmt, ap);
        va_end(ap);
    }
    if (log_stdout) {
        va_start(ap, fmt);
        vdprintf(1, fmt, ap);
        va_end(ap);
    }
}

/* dir + "/" + name into `out`. Returns -1 when it does not fit. */
static int join_path(char *out, size_t cap, const char *dir, const char *name)
{
    int n = snprintf(out, cap, "%s/%s", dir, name);
    return (n < 0 || (size_t)n >= cap) ? -1 : 0;
}

static int all_chars(const char *s, const char *set)
{
    if (*s == '\0') return 0;
    for (; *s != '\0'; ++s) {
        if (strchr(set, *s) == NULL) return 0;
    }
    return 1;
}

/* Classifies a cache directory entry by its name alone. Returns the length of
 * its slot key (prefix plus 16 hex digits) for exactly the names hacman
 * creates, and 0 for anything else. */
static size_t parse_entry(const char *name, gc_key_kind *kind, gc_entry_kind *entry)
{
    static const struct {
        const char *prefix;
        gc_key_kind kind;
    } prefixes[] = {
        {"p-", GC_KEY_P},
        {"c-", GC_KEY_C},
        {"url-", GC_KEY_URL},
        {"cmd-", GC_KEY_CMD},
    };
    const char *rest = NULL;
    size_t      i, len = 0;

    for (i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); ++i) {
        len = strlen(prefixes[i].prefix);
        if (strncmp(name, prefixes[i].prefix, len) == 0) {
            *kind = prefixes[i].kind;
            rest  = name + len;
            break;
        }
    }
    if (rest == NULL) return 0;
    for (i = 0; i < GC_KEY_HEX; ++i) {
        if (rest[i] == '\0' || strchr("0123456789abcdef", rest[i]) == NULL) return 0;
    }
    rest += GC_KEY_HEX;

    if (*rest == '\0') {
        *entry = GC_ENTRY_RECORD;
    } else if (strcmp(rest, ".work") == 0) {
        *entry = GC_ENTRY_WORK;
    } else if (strcmp(rest, ".lock") == 0) {
        *entry = GC_ENTRY_LOCK;
    } else if (strncmp(rest, ".tmp.", 5) == 0 && all_chars(rest + 5, "0123456789")) {
        *entry = GC_ENTRY_TMP;
    } else if (strncmp(rest, ".trash-", 7) == 0 && all_chars(rest + 7, "0123456789abcdef")) {
        *entry = GC_ENTRY_TRASH;
    } else {
        return 0;
    }
    return len + GC_KEY_HEX;
}

/* 16 hex digits that differ between processes and calls. They only need to
 * avoid collisions between trash names; rename() refuses a non-empty target,
 * and the caller retries with fresh digits then. */
static void random_hex(char out17[17])
{
    static unsigned long counter;
    struct {
        long          sec, nsec, pid;
        unsigned long counter;
    } seed;
    struct timespec ts;

    memset(&seed, 0, sizeof(seed));
    clock_gettime(CLOCK_REALTIME, &ts);
    seed.sec     = (long)ts.tv_sec;
    seed.nsec    = (long)ts.tv_nsec;
    seed.pid     = (long)getpid();
    seed.counter = ++counter;
    hm_hash_hex((const char *)&seed, sizeof(seed), out17);
}

/* Closes every descriptor from `first` up. */
static void close_from(int first)
{
    long max, fd;

#if defined(__linux__) && defined(SYS_close_range)
    if (syscall(SYS_close_range, (unsigned int)first, ~0U, 0) == 0) return;
#endif
    max = sysconf(_SC_OPEN_MAX);
    if (max < 0 || max > 65536) max = 65536;
    for (fd = first; fd < max; ++fd) close((int)fd);
}

/* Cuts every tie to the invoking process that could make someone wait for
 * this one, then drops to the lowest CPU and I/O priority. */
static void detach_worker(void)
{
    sigset_t none;
    int      sig, fd;

    /* hacman may be in the middle of forwarding signals to a setup. */
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL);
    for (sig = 1; sig < 65; ++sig) (void)signal(sig, SIG_DFL);

    if (chdir("/") != 0) {
        /* Paths are absolute; the cwd only matters for unmounting. */
    }
    fd = open("/dev/null", O_RDWR);
    if (fd >= 0) {
        dup2(fd, 0);
        dup2(fd, 1);
        dup2(fd, 2);
    }
    close_from(3);

    (void)setpriority(PRIO_PROCESS, 0, 19);
#if defined(__linux__) && defined(SYS_ioprio_set)
    /* IOPRIO_WHO_PROCESS, this process, IOPRIO_CLASS_IDLE. */
    (void)syscall(SYS_ioprio_set, 1, 0, 3 << 13);
#endif
}

/* Takes the lock that serializes cleanup workers. `wait` blocks until it is
 * free; otherwise a busy lock returns -2. Other failures return -1. */
static int lock_gc(const char *dir, int wait)
{
    char         path[HM_PATH_MAX + 16];
    struct flock lock;
    int          fd;

    if (join_path(path, sizeof(path), dir, GC_LOCK_NAME) != 0) return -1;
    fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return -1;

    memset(&lock, 0, sizeof(lock));
    lock.l_type   = F_WRLCK;
    lock.l_whence = SEEK_SET;
    for (;;) {
        if (fcntl(fd, wait ? F_SETLKW : F_SETLK, &lock) == 0) return fd;
        if (errno == EINTR) continue;
        close(fd);
        return (errno == EACCES || errno == EAGAIN) ? -2 : -1;
    }
}

/* Opens gc.log for this worker. `truncate` starts a fresh log; trash sweeps
 * append to whatever the last full pass wrote. */
static void open_log(const char *dir, int truncate)
{
    char path[HM_PATH_MAX + 16];

    if (join_path(path, sizeof(path), dir, GC_LOG_NAME) != 0) return;
    log_fd = open(path,
                  O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW | (truncate ? O_TRUNC : O_APPEND),
                  0600);
}

/* Names of every trash entry in `dir`, collected before any is removed so the
 * directory is not modified while it is being read. Returns the count, with
 * the malloc'd array in *out, or -1 if the directory cannot be read. */
static long list_trash(const char *dir, char ***out)
{
    DIR           *d = opendir(dir);
    struct dirent *e;
    char         **names = NULL;
    long           count = 0, cap = 0;

    *out = NULL;
    if (d == NULL) return -1;
    while ((e = readdir(d)) != NULL) {
        gc_key_kind   kind;
        gc_entry_kind entry;

        if (parse_entry(e->d_name, &kind, &entry) == 0 || entry != GC_ENTRY_TRASH) continue;
        if (count == cap) {
            char **grown;
            cap   = cap ? cap * 2 : 16;
            grown = (char **)realloc(names, (size_t)cap * sizeof(*names));
            if (grown == NULL) break;
            names = grown;
        }
        names[count] = strdup(e->d_name);
        if (names[count] != NULL) ++count;
    }
    closedir(d);
    *out = names;
    return count;
}

/* Removes every trash entry. Each failure is logged and skipped; it never
 * stops the sweep. */
static void sweep_trash(const char *dir, int dry_run)
{
    char **names;
    char   path[HM_PATH_MAX + 64];
    long   i, count = list_trash(dir, &names);

    if (count < 0) {
        gc_log("error: %s: cannot read the cache directory: %s\n", dir, strerror(errno));
        return;
    }
    for (i = 0; i < count; ++i) {
        if (join_path(path, sizeof(path), dir, names[i]) != 0) {
            gc_log("error: %s: path too long\n", names[i]);
        } else if (dry_run) {
            gc_log("would remove %s (trash)\n", names[i]);
        } else if (hm_remove_tree(path) == 0) {
            gc_log("removed %s (trash)\n", names[i]);
        } else {
            gc_log("error: %s: cannot remove trash, kept for the next pass\n", names[i]);
        }
        free(names[i]);
    }
    free(names);
}

static void full_pass(const char *dir, int dry_run);
static int  stamp_due(const char *dir, long now);
static void touch_stamp(const char *dir);
static void fmt_time(long t, char *out, size_t cap);

static void worker_main(const char *dir, gc_mode mode)
{
    char when[32];
    int  lock_fd;

    detach_worker();
    /* A trash sweep waits for a running worker instead of leaving: that
     * worker may have listed the directory before this trash existed. A
     * full pass leaves instead; the running worker does the same job. */
    lock_fd = lock_gc(dir, mode == GC_MODE_TRASH);
    if (lock_fd < 0) _exit(0);
    fmt_time((long)time(NULL), when, sizeof(when));
    if (mode == GC_MODE_TRASH) {
        open_log(dir, 0);
        /* Messages from hm_remove_tree() go to stderr; keep them in the log. */
        if (log_fd >= 0) dup2(log_fd, 2);
        gc_log("trash sweep at %s\n", when);
        sweep_trash(dir, 0);
    } else {
        /* Several runs may have seen the same old stamp; only the first one
         * to get the lock does the pass. Moving the stamp before any work
         * means a pass that keeps crashing still runs only once a day. */
        if (!stamp_due(dir, (long)time(NULL))) _exit(0);
        touch_stamp(dir);
        open_log(dir, 1);
        if (log_fd >= 0) dup2(log_fd, 2);
        gc_log("full pass at %s\n", when);
        full_pass(dir, 0);
    }
    _exit(0);
}

/* Starts a fully detached worker for `dir`. If that fails, nothing is lost:
 * whatever it would have removed waits for the next worker. */
static void spawn_worker(const char *dir, gc_mode mode)
{
    pid_t child;
    int   status;

    child = fork();
    if (child < 0) return;
    if (child == 0) {
        /* The intermediate child leads a new session and exits at once, so
         * the worker is reparented to init (or the nearest subreaper) and
         * can never reacquire a controlling terminal. */
        if (setsid() < 0) _exit(0);
        if (fork() == 0) worker_main(dir, mode);
        _exit(0);
    }
    while (waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
}

int hm_workdir_discard(const char *workdir)
{
    char   trash[HM_PATH_MAX + 32];
    char   dir[HM_PATH_MAX + 1];
    char   rnd[17];
    size_t n = strlen(workdir), base, slash;
    int    attempt;

    /* Only a slot's own <key>.work can turn into <key>.trash-<random>. */
    if (n < 5 || strcmp(workdir + n - 5, ".work") != 0 || n + 32 > sizeof(trash)) {
        return hm_remove_tree(workdir);
    }
    base = n - 5;
    for (slash = base; slash > 0 && workdir[slash - 1] != '/'; --slash) {
    }
    if (slash < 2 || slash > sizeof(dir)) return hm_remove_tree(workdir);
    memcpy(dir, workdir, slash - 1);
    dir[slash - 1] = '\0';

    for (attempt = 0; attempt < 8; ++attempt) {
        random_hex(rnd);
        memcpy(trash, workdir, base);
        memcpy(trash + base, ".trash-", 7);
        memcpy(trash + base + 7, rnd, sizeof(rnd));

        if (rename(workdir, trash) == 0) {
            if (!hm_gc_enabled()) {
                /* The slot is already empty. Trash that cannot be removed
                 * now (the error is reported) waits for a later sweep. */
                (void)hm_remove_tree(trash);
            } else {
                spawn_worker(dir, GC_MODE_TRASH);
            }
            return 0;
        }
        if (errno == ENOENT) return 0; /* nothing to discard */
        if (errno != EEXIST && errno != ENOTEMPTY) break;
    }
    /* Renaming is not possible here; fall back to removing it in place. */
    return hm_remove_tree(workdir);
}

/* --- the full pass ------------------------------------------------------ */

/* One missing source, as remembered in gc.state. */
typedef struct {
    char key[HM_KEY_MAX + 1];
    long since;
} gc_missing;

typedef struct {
    gc_missing *items;
    size_t      count, cap;
} gc_missing_list;

/* Every entry of one slot, as found in the directory listing. */
typedef struct {
    char        key[HM_KEY_MAX + 1];
    gc_key_kind kind;
    size_t      first, count; /* range in the sorted name list */
    int         record, work;
    int         remove;  /* the verdict of the first look                */
    long        missing; /* since when its source is missing, 0 if not   */
} gc_slot;

/* What judging a slot found out. */
typedef struct {
    int  remove;
    long missing;
    char reason[HM_PATH_MAX + 128];
} gc_verdict;

/* Settings of one pass. */
typedef struct {
    const char           *dir;
    long                  now;
    int                   dry_run;
    int                   kill_after; /* test hook, see removal_step()  */
    const gc_missing_list *previous;  /* gc.state from the last pass    */
} gc_pass;

static void fmt_time(long t, char *out, size_t cap)
{
    time_t    value = (time_t)t;
    struct tm tm;

    if (gmtime_r(&value, &tm) == NULL || strftime(out, cap, "%Y-%m-%dT%H:%M:%SZ", &tm) == 0) {
        snprintf(out, cap, "%ld", t);
    }
}

/* The stamp is due when it is missing, older than a day, or more than a
 * day in the future (a clock that was set back). Any other error to stat it
 * means it cannot be written either, so nothing is started. */
static int stamp_due(const char *dir, long now)
{
    char        path[HM_PATH_MAX + 16];
    struct stat st;

    if (join_path(path, sizeof(path), dir, GC_STAMP_NAME) != 0) return 0;
    if (stat(path, &st) != 0) return errno == ENOENT;
    return (long)st.st_mtime <= now - GC_INTERVAL || (long)st.st_mtime > now + GC_INTERVAL;
}

static void touch_stamp(const char *dir)
{
    char path[HM_PATH_MAX + 16];
    int  fd;

    if (join_path(path, sizeof(path), dir, GC_STAMP_NAME) != 0) return;
    fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return;
    (void)futimens(fd, NULL);
    close(fd);
}

/* Kills the worker after removal step `step` if HACMAN_GC_TEST_KILL_AFTER
 * asks for it, so tests can prove that every interruption converges. */
static void removal_step(const gc_pass *pass, int step)
{
    if (pass->kill_after == step) raise(SIGKILL);
}

static int missing_cmp(const void *a, const void *b)
{
    return strcmp(((const gc_missing *)a)->key, ((const gc_missing *)b)->key);
}

static int missing_add(gc_missing_list *list, const char *key, long since)
{
    if (list->count == list->cap) {
        size_t      cap   = list->cap ? list->cap * 2 : 16;
        gc_missing *grown = (gc_missing *)realloc(list->items, cap * sizeof(*grown));
        if (grown == NULL) return -1;
        list->items = grown;
        list->cap   = cap;
    }
    snprintf(list->items[list->count].key, sizeof(list->items[0].key), "%s", key);
    list->items[list->count].since = since;
    ++list->count;
    return 0;
}

static long missing_find(const gc_missing_list *list, const char *key)
{
    gc_missing        probe;
    const gc_missing *hit;

    if (list->count == 0) return 0;
    snprintf(probe.key, sizeof(probe.key), "%s", key);
    hit = (const gc_missing *)bsearch(&probe, list->items, list->count, sizeof(probe),
                                      missing_cmp);
    return hit ? hit->since : 0;
}

/* Reads gc.state. A missing or unreadable state only restarts the grace
 * periods, which delays removals but never hastens one. */
static void load_state(const char *dir, gc_missing_list *list)
{
    char  path[HM_PATH_MAX + 16];
    char *buf, *line, *next;
    FILE *f;
    long  len;

    if (join_path(path, sizeof(path), dir, GC_STATE_NAME) != 0) return;
    f = fopen(path, "re");
    if (f == NULL) return;
    buf = (char *)malloc(1u << 20);
    if (buf == NULL) {
        fclose(f);
        return;
    }
    len = (long)fread(buf, 1, (1u << 20) - 1, f);
    fclose(f);
    buf[len] = '\0';
    if (strncmp(buf, GC_STATE_HEAD, strlen(GC_STATE_HEAD)) != 0) {
        free(buf);
        return;
    }
    for (line = buf + strlen(GC_STATE_HEAD); *line != '\0'; line = next) {
        char *tab, *end;
        long  since;

        next = strchr(line, '\n');
        if (next == NULL) break; /* a truncated last line is ignored */
        *next++ = '\0';
        tab     = strchr(line, '\t');
        if (tab == NULL || (size_t)(tab - line) > HM_KEY_MAX) continue;
        *tab  = '\0';
        since = strtol(tab + 1, &end, 10);
        if (*end != '\0' || since <= 0) continue;
        if (missing_add(list, line, since) != 0) break;
    }
    free(buf);
    qsort(list->items, list->count, sizeof(*list->items), missing_cmp);
}

/* Replaces gc.state atomically with `list`. */
static void save_state(const char *dir, const gc_missing_list *list)
{
    char   path[HM_PATH_MAX + 16], tmp[HM_PATH_MAX + 16];
    FILE  *f;
    size_t i;
    int    fd, ok;

    if (join_path(path, sizeof(path), dir, GC_STATE_NAME) != 0 ||
        join_path(tmp, sizeof(tmp), dir, GC_STATE_TMP) != 0) {
        return;
    }
    fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0 || (f = fdopen(fd, "w")) == NULL) {
        if (fd >= 0) close(fd);
        gc_log("error: %s: cannot write: %s\n", tmp, strerror(errno));
        return;
    }
    ok = fputs(GC_STATE_HEAD, f) >= 0;
    for (i = 0; ok && i < list->count; ++i) {
        ok = fprintf(f, "%s\t%ld\n", list->items[i].key, list->items[i].since) > 0;
    }
    if (fclose(f) != 0 || !ok || rename(tmp, path) != 0) {
        gc_log("error: %s: cannot write: %s\n", path, strerror(errno));
        unlink(tmp);
    }
}

/* Decides whether a p- or c- slot with a record must go. Judging only reads,
 * so it runs once to collect gc.state and again under the slot's lock right
 * before removing anything. `previous` supplies when a missing source was
 * first seen missing. */
static void judge_record(const gc_pass *pass, const gc_slot *slot, gc_verdict *v)
{
    char        path[HM_PATH_MAX + 16];
    char        buf[HM_RECORD_MAX + 1];
    char        when[32];
    char        hash[17];
    const char *source = NULL, *line;
    struct stat st;
    ssize_t     len;
    long        since;
    int         fd;

    v->remove    = 0;
    v->missing   = 0;
    v->reason[0] = '\0';

    if (join_path(path, sizeof(path), pass->dir, slot->key) != 0) return;
    fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        if (errno == ELOOP) {
            /* hacman writes records with rename(); a symlink is foreign and
             * is removed as an entry, never followed. */
            v->remove = 1;
            snprintf(v->reason, sizeof(v->reason), "the record is a symlink");
        } else if (errno == ENOENT) {
            /* Removed since the listing; the next pass judges what is left. */
        } else {
            snprintf(v->reason, sizeof(v->reason), "cannot read the record: %s", strerror(errno));
        }
        return;
    }
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        close(fd);
        snprintf(v->reason, sizeof(v->reason), "the record is not a regular file");
        return;
    }
    len = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (len < 0) {
        snprintf(v->reason, sizeof(v->reason), "cannot read the record: %s", strerror(errno));
        return;
    }
    buf[len] = '\0';

    /* Only the format this hacman writes is understood. A newer hacman's
     * record may mean something else entirely. */
    if (strncmp(buf, "#hacman-cache 2 ", 16) != 0) {
        snprintf(v->reason, sizeof(v->reason), "unknown record format");
        return;
    }
    for (line = buf; line != NULL; line = strchr(line, '\n') ? strchr(line, '\n') + 1 : NULL) {
        if (strncmp(line, "source\t", 7) == 0) {
            char *end;
            source = line + 7;
            end    = strchr((char *)source, '\n');
            if (end != NULL) *end = '\0';
            break;
        }
    }
    if (source == NULL) {
        snprintf(v->reason, sizeof(v->reason), "the record names no source");
        return;
    }

    if (slot->kind == GC_KEY_C) {
        if (strcmp(source, "-") != 0) {
            snprintf(v->reason, sizeof(v->reason), "a content-addressed record names a source");
            return;
        }
        if ((long)st.st_mtime <= pass->now - GC_UNUSED_KEEP) {
            fmt_time((long)st.st_mtime, when, sizeof(when));
            v->remove = 1;
            snprintf(v->reason, sizeof(v->reason), "unused since %s", when);
        }
        return;
    }

    /* The record is only trusted to describe this slot if its source path
     * is the one the slot is named after. A path whose tab or newline was
     * replaced when the record was written never matches and is kept. */
    hm_hash_hex(source, strlen(source), hash);
    if (strcmp(source, "-") == 0 || strcmp(slot->key + 2, hash) != 0) {
        snprintf(v->reason, sizeof(v->reason), "the source line does not match the slot name");
        return;
    }
    if (stat(source, &st) == 0) return; /* the project file is still there */
    if (errno != ENOENT && errno != ENOTDIR) {
        /* Unreadable is not missing: a permission change or an unmounted
         * file system must not cost anyone their setup. */
        snprintf(v->reason, sizeof(v->reason), "cannot check source %.*s: %s", HM_PATH_MAX,
                 source, strerror(errno));
        return;
    }
    since = missing_find(pass->previous, slot->key);
    if (since == 0 || since > pass->now) since = pass->now;
    v->missing = since;
    fmt_time(since, when, sizeof(when));
    v->remove = since <= pass->now - GC_MISSING_KEEP;
    snprintf(v->reason, sizeof(v->reason), "source %.*s missing since %s", HM_PATH_MAX, source,
             when);
}

/* Decides about a whole slot from its entries and, if it has one, its
 * record. */
static void judge_slot(const gc_pass *pass, const gc_slot *slot, int record, gc_verdict *v)
{
    v->remove    = 0;
    v->missing   = 0;
    v->reason[0] = '\0';

    if (slot->kind == GC_KEY_URL || slot->kind == GC_KEY_CMD) {
        v->remove = 1;
        snprintf(v->reason, sizeof(v->reason), "slot of an older hacman");
    } else if (record) {
        judge_record(pass, slot, v);
    } else {
        /* A failed first setup leaves a work directory, and a removal that
         * was interrupted a lock file. A setup in progress holds the lock,
         * which removal requires. */
        v->remove = 1;
        snprintf(v->reason, sizeof(v->reason), "no record");
    }
}

static int exists(const char *path)
{
    struct stat st;
    return lstat(path, &st) == 0;
}

/* Removes one slot under its update lock, in an order that leaves a state
 * the next pass finishes, wherever the worker dies:
 *
 *   1. take the lock, without waiting; a busy slot is kept for later
 *   2. make sure the locked file is still the slot's lock file
 *   3. judge again: a run may have used or replaced the slot meanwhile
 *   4. unlink the record     - the slot is now invalid, never half-valid
 *   5. rename .work to trash - the slot is now empty
 *   6. unlink the lock file, then release it
 *   7. remove the trash
 *
 * HACMAN_GC_TEST_KILL_AFTER=N kills the worker at point N: 1 lock taken,
 * 2 record unlinked, 3 work directory renamed, 4 lock file removed, 5 trash
 * removed. */
static void remove_slot(const gc_pass *pass, const gc_slot *slot)
{
    char         record[HM_PATH_MAX + 64], work[sizeof(record) + 8], lock_path[sizeof(record) + 8];
    char         trash[sizeof(record) + 32], rnd[17];
    struct flock lock;
    struct stat  held, named;
    gc_verdict   v;
    int          fd, attempt, trashed = 0;

    if (join_path(record, sizeof(record), pass->dir, slot->key) != 0) return;
    snprintf(work, sizeof(work), "%s.work", record);
    snprintf(lock_path, sizeof(lock_path), "%s.lock", record);

    fd = open(lock_path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) {
        gc_log("kept %s: cannot open its lock: %s\n", slot->key, strerror(errno));
        return;
    }
    memset(&lock, 0, sizeof(lock));
    lock.l_type   = F_WRLCK;
    lock.l_whence = SEEK_SET;
    if (fcntl(fd, F_SETLK, &lock) != 0) {
        gc_log("kept %s: in use\n", slot->key);
        close(fd);
        return;
    }
    removal_step(pass, 1);
    if (fstat(fd, &held) != 0 || stat(lock_path, &named) != 0 || held.st_dev != named.st_dev ||
        held.st_ino != named.st_ino) {
        /* Another remover got here first; its result is judged next time. */
        close(fd);
        return;
    }
    judge_slot(pass, slot, exists(record), &v);
    if (!v.remove) {
        if (v.reason[0] != '\0') gc_log("kept %s: %s\n", slot->key, v.reason);
        close(fd);
        return;
    }

    if (unlink(record) != 0 && errno != ENOENT) {
        gc_log("kept %s: cannot remove the record: %s\n", slot->key, strerror(errno));
        close(fd);
        return;
    }
    removal_step(pass, 2);
    for (attempt = 0; attempt < 8; ++attempt) {
        random_hex(rnd);
        snprintf(trash, sizeof(trash), "%s.trash-%s", record, rnd);
        if (rename(work, trash) == 0) {
            trashed = 1;
            break;
        }
        if (errno != EEXIST && errno != ENOTEMPTY) break;
    }
    if (!trashed && errno != ENOENT) {
        gc_log("error: %s: cannot move the work directory aside: %s\n", slot->key,
               strerror(errno));
        close(fd);
        return;
    }
    removal_step(pass, 3);
    unlink(lock_path);
    close(fd);
    removal_step(pass, 4);
    if (trashed && hm_remove_tree(trash) != 0) {
        gc_log("error: %s: cannot remove its trash, kept for the next pass\n", slot->key);
    }
    removal_step(pass, 5);
    gc_log("removed %s (%s)\n", slot->key, v.reason);
}

static int name_cmp(const void *a, const void *b)
{
    return strcmp(*(char *const *)a, *(char *const *)b);
}

/* Every cache entry hacman could have created, sorted, so the entries of one
 * slot are adjacent: <key> sorts before <key>.<anything>. */
static long list_entries(const char *dir, char ***out)
{
    DIR           *d = opendir(dir);
    struct dirent *e;
    char         **names = NULL;
    long           count = 0, cap = 0;

    *out = NULL;
    if (d == NULL) return -1;
    while ((e = readdir(d)) != NULL) {
        gc_key_kind   kind;
        gc_entry_kind entry;

        if (parse_entry(e->d_name, &kind, &entry) == 0) continue;
        if (count == cap) {
            char **grown;
            cap   = cap ? cap * 2 : 64;
            grown = (char **)realloc(names, (size_t)cap * sizeof(*names));
            if (grown == NULL) break;
            names = grown;
        }
        names[count] = strdup(e->d_name);
        if (names[count] != NULL) ++count;
    }
    closedir(d);
    if (count > 0) qsort(names, (size_t)count, sizeof(*names), name_cmp);
    *out = names;
    return count;
}

/* Removes a single trash or temporary entry. */
static void remove_entry(const gc_pass *pass, const char *name, const char *why)
{
    char path[HM_PATH_MAX + 64];

    if (join_path(path, sizeof(path), pass->dir, name) != 0) return;
    if (pass->dry_run) {
        gc_log("would remove %s (%s)\n", name, why);
    } else if (hm_remove_tree(path) == 0) {
        gc_log("removed %s (%s)\n", name, why);
    } else {
        gc_log("error: %s: cannot remove, kept for the next pass\n", name);
    }
}

static void full_pass(const char *dir, int dry_run)
{
    gc_missing_list previous = {NULL, 0, 0}, current = {NULL, 0, 0};
    gc_pass         pass;
    gc_slot        *slots = NULL;
    char          **names;
    const char     *hook;
    size_t          slot_count = 0, i, j;
    long            count;

    memset(&pass, 0, sizeof(pass));
    pass.dir      = dir;
    pass.now      = (long)time(NULL);
    pass.dry_run  = dry_run;
    pass.previous = &previous;
    hook          = getenv("HACMAN_GC_TEST_KILL_AFTER");
    if (hook != NULL) pass.kill_after = atoi(hook);

    count = list_entries(dir, &names);
    if (count < 0) {
        /* No cache directory yet means nothing to clean. */
        if (errno != ENOENT) {
            gc_log("error: %s: cannot read the cache directory: %s\n", dir, strerror(errno));
        }
        return;
    }
    load_state(dir, &previous);

    /* Group the sorted entries into slots. */
    slots = (gc_slot *)calloc((size_t)count + 1, sizeof(*slots));
    for (i = 0; slots != NULL && i < (size_t)count; ++i) {
        gc_key_kind   kind;
        gc_entry_kind entry;
        size_t        key_len = parse_entry(names[i], &kind, &entry);
        gc_slot      *slot    = slot_count ? &slots[slot_count - 1] : NULL;

        if (slot == NULL || strncmp(slot->key, names[i], key_len) != 0 ||
            slot->key[key_len] != '\0') {
            slot = &slots[slot_count++];
            memcpy(slot->key, names[i], key_len);
            slot->key[key_len] = '\0';
            slot->kind         = kind;
            slot->first        = i;
        }
        ++slot->count;
        if (entry == GC_ENTRY_RECORD) slot->record = 1;
        if (entry == GC_ENTRY_WORK) slot->work = 1;
    }

    /* First look: judge every slot and record which sources are missing,
     * so that gc.state is written before anything is removed. */
    for (i = 0; slots != NULL && i < slot_count; ++i) {
        gc_slot   *slot = &slots[i];
        gc_verdict v;
        int        has_slot_entry = slot->record || slot->work;

        /* A slot of only temporary and trash entries has nothing to judge;
         * a lock file alone is a removal that was interrupted. */
        for (j = slot->first; !has_slot_entry && j < slot->first + slot->count; ++j) {
            gc_key_kind   kind;
            gc_entry_kind entry;
            parse_entry(names[j], &kind, &entry);
            if (entry == GC_ENTRY_LOCK) has_slot_entry = 1;
        }
        if (!has_slot_entry) continue;
        judge_slot(&pass, slot, slot->record, &v);
        slot->remove  = v.remove;
        slot->missing = v.missing;
        if (v.missing != 0) missing_add(&current, slot->key, v.missing);
        if (dry_run) {
            if (v.remove) {
                gc_log("would remove %s (%s)\n", slot->key, v.reason);
            } else if (v.reason[0] != '\0') {
                gc_log("kept %s: %s\n", slot->key, v.reason);
            }
        } else if (!v.remove && v.reason[0] != '\0') {
            gc_log("kept %s: %s\n", slot->key, v.reason);
        }
    }
    if (!dry_run) save_state(dir, &current);

    /* Second look: remove, re-checking each slot under its lock. */
    for (i = 0; slots != NULL && i < slot_count; ++i) {
        gc_slot *slot = &slots[i];

        for (j = slot->first; j < slot->first + slot->count; ++j) {
            gc_key_kind   kind;
            gc_entry_kind entry;
            struct stat   st;
            char          path[HM_PATH_MAX + 64];

            parse_entry(names[j], &kind, &entry);
            if (entry == GC_ENTRY_TRASH) {
                remove_entry(&pass, names[j], "trash");
            } else if (entry == GC_ENTRY_TMP && join_path(path, sizeof(path), dir, names[j]) == 0 &&
                       lstat(path, &st) == 0 && (long)st.st_mtime <= pass.now - GC_TMP_KEEP) {
                remove_entry(&pass, names[j], "interrupted record write");
            }
        }
        if (slot->remove && !dry_run) remove_slot(&pass, slot);
    }

    for (i = 0; i < (size_t)count; ++i) free(names[i]);
    free(names);
    free(slots);
    free(previous.items);
    free(current.items);
}

void hm_gc_maybe(const char *dir)
{
    const hm_env *env = hm_env_get();

    /* A nested run is part of its parent's setup; the parent's own run is
     * the one that triggers. */
    if (!hm_gc_enabled() || env->name != NULL) return;
    if (stamp_due(dir, (long)time(NULL))) spawn_worker(dir, GC_MODE_FULL);
}

int hm_gc_run(const char *dir, int dry_run)
{
    int lock_fd = -1;

    log_stdout = 1;
    if (!dry_run) {
        /* Waits for a background worker, so that the pass afterwards sees
         * the result of the one before. */
        lock_fd = lock_gc(dir, 1);
        if (lock_fd == -1 && errno != ENOENT) {
            hm_err("hacman: %s: cannot lock the cache for cleanup: %s\n", dir, strerror(errno));
            return -1;
        }
        if (lock_fd >= 0) {
            char when[32];
            touch_stamp(dir);
            open_log(dir, 1);
            fmt_time((long)time(NULL), when, sizeof(when));
            if (log_fd >= 0) dprintf(log_fd, "full pass at %s (hacman --gc)\n", when);
        }
    }
    full_pass(dir, dry_run);
    if (log_fd >= 0) close(log_fd);
    log_fd = -1;
    if (lock_fd >= 0) close(lock_fd);
    return 0;
}
